#!/usr/bin/env python
"""Preview a T-SQL deploy script one GO batch at a time, then run it only on --apply.

A deploy script is a list of batches separated by GO. GO is not T-SQL: the
SQL Server utilities strip it and send each batch on its own, and an ODBC
client that sends a GO line gets a syntax error. So a script runner has to
split on GO itself, and a runner that does so and then executes at once turns
one typo in batch 9 into eight batches already committed.

This tool checks by default. It splits the file, sends every batch to the
server under SET PARSEONLY ON (the server parses and does not compile or
execute), and prints one line per batch. Nothing is written. --apply parses
every batch first and runs none of them if any batch fails to parse.

It also refuses what it does not understand: an unknown argument, an
abbreviated flag (--app is not --apply), a GO line with trailing junk, a GO
inside a comment or string, a sqlcmd directive, and a script that touches
PARSEONLY, NOEXEC, FMTONLY, SHOWPLAN_* or IMPLICIT_TRANSACTIONS itself.

    python sqldeploy.py --self-test
    python sqldeploy.py deploy.sql --split-only
    python sqldeploy.py deploy.sql --server HOST --database DB
    python sqldeploy.py deploy.sql --server HOST --database DB --apply

--last-deployed OLD.sql names the script as it was last deployed. A procedure,
view, function or trigger whose text on the server is neither the old text nor
the new one was changed there, and the deploy is refused before any batch runs.

Windows authentication only (Trusted_Connection=yes). No password is read,
stored or printed, and string literals in the script are masked in summaries.
The driver is pyodbc, imported only when a connection is
needed, so --split-only and --self-test need nothing installed.
"""
import argparse
import collections
import contextlib
import io
import os
import re
import shutil
import sys
import tempfile

EXIT_OK = 0
EXIT_REFUSED = 1        # a problem in the script, or a batch that does not parse
EXIT_APPLY_FAILED = 2   # --apply stopped part way: earlier batches are committed
EXIT_CONNECT = 3        # could not connect, or could not enter parse-only mode
EXIT_USAGE = 64

DEFAULT_ODBC_DRIVER = "ODBC Driver 18 for SQL Server"
SUMMARY_WIDTH = 80
DETAIL_WIDTH = 300
COMMENTS_ONLY = "(comments only)"

MAX_GO_COUNT = 10000    # a larger GO count is refused, not run that many times
MASK = "***"

# quoted: the batch holds a string or hex literal. tran: it holds BEGIN
# TRANSACTION. apos: its string literals that contain an apostrophe, with
# doubled quotes undoubled and white space squeezed, as a server may echo them.
# dynamic: it runs text built from a string, EXEC('...') or sp_executesql, which
# the tool cannot parse.
Batch = collections.namedtuple(
    "Batch", "index first_line last_line text empty summary repeat quoted tran "
             "apos dynamic")

_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
# GO as a word at the start of a line. GOTO, GO_1 and GO5 are not GO.
_GO_RE = re.compile(r"^\s*GO(?![\w@#$])(.*)$", re.IGNORECASE)
# GO as a word anywhere after code or a leading comment on a line, so both
# "SELECT 1 GO;" and "SELECT 1 GO DROP TABLE t" are seen.
# Run on comment-free, literal-free text. Dots and brackets before GO mean a
# name (dbo.go), so they do not match.
_GO_AFTER_RE = re.compile(r"(?<![\w@#$.\]])GO(?![\w@#$])", re.IGNORECASE)
_GO_TAIL_RE = re.compile(r"^(?:\s+([0-9]+))?\s*(?:--.*)?$")
_PARSEONLY_RE = re.compile(r"\bPARSEONLY\b", re.IGNORECASE)
# Settings that stop later batches from running while the server still says OK.
# The Microsoft pages for each say statements are not executed (NOEXEC,
# SHOWPLAN_*), only metadata comes back (FMTONLY), or a transaction stays open
# (IMPLICIT_TRANSACTIONS). The SET statements page says one SET can name
# several options ("SET QUOTED_IDENTIFIER, ANSI_NULLS ON"), so the option may
# follow a comma list: SET NOCOUNT, NOEXEC ON.
_MODE_RE = re.compile(
    r"\bSET\s+(?:[A-Z_]+\s*,\s*)*(NOEXEC|FMTONLY|SHOWPLAN_ALL|SHOWPLAN_TEXT|"
    r"SHOWPLAN_XML|IMPLICIT_TRANSACTIONS)\b", re.IGNORECASE)
_TRAN_RE = re.compile(r"\bBEGIN\s+(?:DISTRIBUTED\s+)?TRAN(?:SACTION)?\b",
                      re.IGNORECASE)
# EXEC or EXECUTE with a parenthesis or a string after it, or sp_executesql,
# bare, in brackets or in double quotes. Run on text where each single-quoted
# literal is a bare quote pair and names keep their delimiters, so EXEC N'...'
# and [sys].[sp_executesql] are seen and a word inside a literal is not.
_DYNAMIC_RE = re.compile(
    r"\bEXEC(?:UTE)?(?![\w@#$])\s*(?:\(|N?')|\bsp_executesql\b"
    r"|[\[\"]\s*sp_executesql\s*[\]\"]", re.IGNORECASE)
_QUOTED_DETAIL_RE = re.compile(r"'(?:[^']|'')*'")
# A hex literal of four bytes or more: a password hash, a SID or a key blob.
_HEX_RE = re.compile(r"(?<![\w@#$])0[xX][0-9A-Fa-f]{8,}")
# Msg 2601 and 2627 are expected to print the key value in parentheses, not
# in quotes. Not seen on a real server.
_KEY_DETAIL_RE = re.compile(r"(duplicate key value is )\(.*\)\.", re.IGNORECASE)
_FLAG_NAME_RE = re.compile(r"--[A-Za-z][A-Za-z0-9-]{0,39}\Z")
_DIRECTIVE_RE = re.compile(r"^\s*:[A-Za-z]", re.MULTILINE)
# A sqlcmd scripting variable, $(Name). The sqlcmd page says the -x option
# exists for strings in INSERT statements "that have the same format as regular
# variables", so sqlcmd expands them inside strings too.
_VARIABLE_RE = re.compile(r"\$\([A-Za-z_][A-Za-z0-9_]*\)")
# The header of a module batch, after white space and comments. A name part is
# [x], "x" or bare. CREATE has to be the first statement of its batch, so a
# batch defines one module at most.
_NAME_PART = r'(?:\[(?:[^\]]|\]\])+\]|"(?:[^"]|"")+"|[\w@#$]+)'
_MODULE_RE = re.compile(
    r"((?:\s|--[^\r\n]*|/\*(?:(?!/\*|\*/).)*\*/)*)"
    r"(?:CREATE\s+OR\s+ALTER|CREATE|ALTER)\s+"
    r"(PROC(?:EDURE)?|VIEW|FUNCTION|TRIGGER)\s*"
    r"((?:%s\s*\.\s*)*%s)" % (_NAME_PART, _NAME_PART),
    re.IGNORECASE | re.DOTALL)
_MODULE_CODE_RE = re.compile(
    r"\s*(?:CREATE\s+OR\s+ALTER|CREATE|ALTER)\s+"
    r"(?:PROC(?:EDURE)?|VIEW|FUNCTION|TRIGGER)\b", re.IGNORECASE)
_DDL_TRIGGER_RE = re.compile(r"\s*ON\s+(?:DATABASE|ALL\s+SERVER)\b", re.IGNORECASE)
_UNSAFE_CHARS_RE = re.compile(r"[^\x20-\x7e]")
_BAD_CONN_VALUE_RE = re.compile(r"[;{}\x00-\x1f]")


# ------------------------------------------------------------ pure core

def ascii_safe(text):
    """Printable ASCII only, so output never breaks a console or injects escapes."""
    return _UNSAFE_CHARS_RE.sub("?", text)


def one_line(text, width):
    return ascii_safe(" ".join(str(text).split()))[:width]


def decode_sql(data):
    """Decode script bytes. SSMS saves UTF-16 with a BOM; most editors save UTF-8.

    A NUL character is refused. UTF-16 without a BOM, and UTF-32, decode as
    UTF-8 or UTF-16 into text full of NULs, which the driver may cut short.
    """
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16")
    elif data[:3] == b"\xef\xbb\xbf":
        text = data[3:].decode("utf-8")
    else:
        text = data.decode("utf-8")
    if "\x00" in text:
        raise ValueError("the script holds a NUL character; save it as "
                         "UTF-8, or as UTF-16 with a byte-order mark")
    return text


def _scan_line(line, depth, quote):
    """Walk one line (no terminator). Returns (visible, depth, quote).

    visible is the line with comments blanked and string and identifier text
    kept. Block comments nest, as the Microsoft block-comment page documents.
    """
    out = []
    i = 0
    n = len(line)
    while i < n:
        two = line[i:i + 2]
        c = line[i]
        if depth:
            if two == "/*":
                depth += 1
                i += 2
            elif two == "*/":
                depth -= 1
                i += 2
            else:
                i += 1
            out.append(" ")
        elif quote:
            out.append(c)
            if quote == "[":
                if c == "]":
                    if line[i + 1:i + 2] == "]":
                        out.append("]")
                        i += 1
                    else:
                        quote = None
            elif c == quote:
                quote = None
            i += 1
        elif two == "--":
            break
        elif two == "/*":
            depth = 1
            out.append(" ")
            i += 2
        else:
            if c in "'\"[":
                quote = c
            out.append(c)
            i += 1
    return "".join(out), depth, quote


def _walk(text):
    """Yield (char, quote, role) for every character of comment-free text.

    quote is None, "'", '"' or "[" (the container). role is "code", "delim"
    (an opening or closing quote) or "body". A doubled ]] inside a bracketed
    name is an escape and stays in the body. A doubled quote closes and
    reopens, which is the same text.
    """
    quote = None
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if quote is None:
            if c in "'\"[":
                quote = c
                yield c, c, "delim"
            else:
                yield c, None, "code"
        elif c == ("]" if quote == "[" else quote):
            if quote == "[" and text[i + 1:i + 2] == "]":
                yield c, quote, "body"
                i += 1
                yield text[i], quote, "body"
            else:
                yield c, quote, "delim"
                quote = None
        else:
            yield c, quote, "body"
        i += 1


def _code_only(visible):
    """Blank string and identifier text, so a word inside a literal never matches."""
    return "".join(c if role == "code" else " " for c, _, role in _walk(visible))


def _code_and_strings(visible):
    """Code and names kept, single-quoted literals shortened to a quote pair."""
    out = []
    for c, quote, role in _walk(visible):
        if role == "code" or quote in ('"', "["):
            out.append(c)
        elif quote == "'" and role == "delim":
            out.append("'")
        else:
            out.append(" ")
    return "".join(out)


def _mask_literals(visible):
    """Replace string literal text and long hex literals with ***, so a secret is not echoed.

    Bracketed names stay: they are identifiers, not data.
    """
    out = []
    code = []
    masked = False
    for c, quote, role in _walk(visible):
        if role == "code":
            code.append(c)
            masked = False
            continue
        out.append(_HEX_RE.sub(MASK, "".join(code)))
        del code[:]
        if role != "body" or quote == "[":
            out.append(c)
            masked = False
        elif not masked:
            out.append(MASK)
            masked = True
    out.append(_HEX_RE.sub(MASK, "".join(code)))
    return "".join(out)


def _apostrophe_literals(visible):
    """String literals that contain an apostrophe, as the server would echo them.

    A doubled quote inside a literal is one apostrophe. The server may print
    it undoubled ('it's'), which the quote-pair mask in server_detail cannot
    follow, so server_detail replaces these whole.
    """
    found = []
    state = {"cur": None, "inside": False, "closed": None}

    def done():
        cur = state["cur"]
        if cur is not None and "'" in cur:
            found.append(" ".join(cur.split()))
        state.update(cur=None, inside=False, closed=None)

    for c, quote, role in _walk(visible):
        if quote not in ("'", '"'):
            done()
        elif role == "body":
            state["cur"] += c
        elif state["inside"]:
            state.update(inside=False, closed=quote)
        elif state["closed"] == quote:
            state.update(cur=state["cur"] + quote, inside=True, closed=None)
        else:
            done()
            state.update(cur="", inside=True)
    done()
    return tuple(found)


def server_detail(exc, batch):
    """One line of driver text. Quoted text is masked when the batch has a literal.

    The server often repeats the token it stopped at, which can be a literal.
    """
    args = getattr(exc, "args", ())
    # pyodbc raises Error(sqlstate, message). str() of that is a tuple repr,
    # which doubles backslashes and escapes apostrophes, so the literal masks
    # below would not match. Use the message text itself.
    if len(args) == 2 and isinstance(args[1], str):
        raw = args[1]
    else:
        raw = str(exc)
    text = " ".join(raw.split())
    text = _KEY_DETAIL_RE.sub(r"\1(%s)." % MASK, text)
    if batch.quoted:
        for literal in batch.apos:
            # The server keeps the padding of a literal, which the squeeze above
            # collapsed to one space, so allow one space inside each quote.
            text = re.sub("' ?%s ?'" % re.escape(literal), "'%s'" % MASK, text)
        text = _QUOTED_DETAIL_RE.sub("'%s'" % MASK, text)
        text = _HEX_RE.sub(MASK, text)
    return one_line(text, DETAIL_WIDTH)


def split_script(text):
    """Split a script on GO lines. Returns (batches, problems).

    problems is a list of (line_number, message). Any problem means the script
    must not run, because the split is not certain.
    """
    batches = []
    problems = []
    raw = []
    vis = []
    state = {"start": 1}
    depth = 0
    quote = None

    def flush(last_line, repeat):
        body = "".join(raw)
        visible_text = "\n".join(vis)
        del raw[:]
        del vis[:]
        first = state["start"]
        if body.strip():
            masked = _mask_literals(visible_text)
            summary = COMMENTS_ONLY
            empty = True
            for one in masked.split("\n"):
                squeezed = one_line(one, SUMMARY_WIDTH)
                if squeezed:
                    summary = squeezed
                    empty = False
                    break
            index = len(batches) + 1
            code = _code_only(visible_text)
            dynamic = bool(_DYNAMIC_RE.search(_code_and_strings(visible_text)))
            batches.append(Batch(index, first, last_line, body, empty,
                                 summary, repeat, masked != visible_text,
                                 bool(_TRAN_RE.search(code)),
                                 _apostrophe_literals(visible_text), dynamic))
            # A dynamic batch can hold a setting inside its string, so the
            # settings scan reads its literals too. A false refusal is the
            # safe direction.
            scan = visible_text if dynamic else code
            if _PARSEONLY_RE.search(scan):
                problems.append((first, "batch %d mentions PARSEONLY; the "
                                 "setting takes effect at parse time, so a "
                                 "script must not change it" % index))
            mode = _MODE_RE.search(scan)
            if mode:
                problems.append((first, "batch %d sets %s; that setting "
                                 "stops later batches from running while the "
                                 "server reports success, so a script must "
                                 "not set it" % (index, mode.group(1).upper())))
            if _DIRECTIVE_RE.search(code):
                problems.append((first, "batch %d has a sqlcmd directive "
                                 "(a line starting with a colon); this tool "
                                 "does not run sqlcmd scripts" % index))
            if _VARIABLE_RE.search(visible_text):
                problems.append((first, "batch %d has a sqlcmd variable "
                                 "reference such as $(Name); this tool does "
                                 "not expand variables, so the server would "
                                 "get the text as written" % index))
        state["start"] = last_line + 2

    lines = _LINE_RE.findall(text)
    for number, line in enumerate(lines, 1):
        body = line.rstrip("\r\n")
        match = _GO_RE.match(body)
        if match and (depth or quote):
            problems.append((number, "a GO line sits inside an open comment "
                             "or string; the Microsoft GO page does not say "
                             "how the utilities treat it"))
        elif match:
            tail = _GO_TAIL_RE.match(match.group(1))
            repeat = 1
            if not tail:
                problems.append((number, "malformed GO line: only a count "
                                 "and a -- comment may follow GO"))
            elif tail.group(1):
                digits = tail.group(1)
                # int() on thousands of digits raises on Python 3.11 and later
                repeat = int(digits) if len(digits) < 10 else 0
                if not 1 <= repeat <= MAX_GO_COUNT:
                    problems.append((number, "GO count must be a positive "
                                     "integer no larger than %d" %
                                     MAX_GO_COUNT))
                    repeat = 1
            flush(number - 1, repeat)
            continue
        raw.append(line)
        in_quote = quote
        visible, depth, quote = _scan_line(body, depth, quote)
        vis.append(visible)
        # A line that starts inside a literal or name is walked from that
        # open quote, so a closing quote before GO still counts as code.
        if _GO_AFTER_RE.search(_code_only((in_quote or "") + visible)):
            problems.append((number, "GO follows code or a comment on the "
                             "same line; the Microsoft GO page says GO must "
                             "be alone on its line, so the tool cannot tell "
                             "where the batch ends"))
    if depth or quote:
        problems.append((len(lines), "the script ends inside an unclosed "
                         "comment, string or bracketed name"))
    flush(len(lines), 1)
    return batches, problems


def _strip_comments(text):
    depth, quote, out = 0, None, []
    for line in _LINE_RE.findall(text):
        visible, depth, quote = _scan_line(line.rstrip("\r\n"), depth, quote)
        out.append(visible)
    return "\n".join(out)


def module_of(text):
    """(name, comparable text) of the module a batch defines, or None.

    name is delimited, such as [dbo].[p]. SQL Server stores ALTER and CREATE OR
    ALTER as CREATE and keeps the rest, so the header is rewritten to one form.
    Line endings and white space at the end of a line are not compared. Raises
    ValueError when the batch defines a module that cannot be looked up.
    """
    if not _MODULE_CODE_RE.match(_strip_comments(text)):
        return None
    head = _MODULE_RE.match(text)
    if not head:
        raise ValueError("its header cannot be read (a comment inside the "
                         "header, or nested comments before it)")
    before, kind, name = head.groups()
    rest = text[head.end():]
    if kind.upper() == "TRIGGER" and _DDL_TRIGGER_RE.match(rest):
        raise ValueError("a trigger on a database or a server cannot be "
                         "looked up by name")
    parts = []
    for part in re.findall(_NAME_PART, name):
        if part[0] == "[":
            part = part[1:-1].replace("]]", "]")
        elif part[0] == '"':
            part = part[1:-1].replace('""', '"')
        parts.append("[%s]" % part.replace("]", "]]"))
    name = ".".join(parts)
    body = "%sCREATE %s %s%s" % (before, kind.upper()[:4], name.lower(), rest)
    return name, "\n".join(
        line.rstrip() for line in body.strip().splitlines())


def modules_in(batches):
    """[(batch, name, text)]. Raises ValueError and names the batch."""
    found = []
    for b in batches:
        try:
            module = module_of(b.text)
        except ValueError as exc:
            raise ValueError("%s: %s" % (batch_label(b), exc))
        if module:
            found.append((b,) + module)
    return found


def build_conn_string(server, database, driver, trust_server_certificate):
    """ODBC connection string, Windows authentication, encrypted.

    Encrypt=yes is written out because ODBC Driver 17 defaults to no.
    """
    for label, value in (("server", server), ("database", database),
                         ("odbc driver", driver)):
        if not value or _BAD_CONN_VALUE_RE.search(value):
            raise ValueError("%s is empty or holds a character that is not "
                             "allowed in a connection string value (a "
                             "semicolon, a brace or a control character)"
                             % label)
    parts = ["DRIVER={%s}" % driver, "SERVER=%s" % server,
             "DATABASE=%s" % database, "Trusted_Connection=yes",
             "Encrypt=yes"]
    if trust_server_certificate:
        parts.append("TrustServerCertificate=yes")
    return ";".join(parts) + ";"


def batch_label(batch):
    return "batch %d (lines %d-%d)" % (batch.index, batch.first_line,
                                       batch.last_line)


def format_split(batches):
    rows = []
    for b in batches:
        rows.append("  %s: %d chars%s%s: %s" % (
            batch_label(b), len(b.text),
            " x%d" % b.repeat if b.repeat > 1 else "",
            " [dynamic SQL]" if b.dynamic else "", b.summary))
    return rows


def format_check(results):
    """results: list of (batch, status, detail). Returns output lines."""
    rows = []
    for b, status, detail in results:
        if status == "clean":
            rows.append("  %s: parses clean%s, %d chars%s: %s" % (
                batch_label(b),
                " (dynamic SQL text not parsed)" if b.dynamic else "",
                len(b.text),
                " x%d" % b.repeat if b.repeat > 1 else "", b.summary))
        elif status == "skipped":
            rows.append("  %s: skipped, nothing to run" % batch_label(b))
        else:
            rows.append("  %s: PARSE ERROR: %s" % (batch_label(b), b.summary))
            rows.append("      %s" % detail)
    return rows


# ------------------------------------------------------------ database I/O

def parse_check(cur, err, batches):
    """Send each batch under SET PARSEONLY ON. Returns (batch, status, detail).

    If SET PARSEONLY ON fails, the exception propagates before any batch is
    sent. PARSEONLY is switched off again even when a batch raises.
    """
    cur.execute("SET PARSEONLY ON")
    results = []
    try:
        for b in batches:
            if b.empty:
                results.append((b, "skipped", ""))
                continue
            try:
                cur.execute(b.text)
            except err as exc:
                results.append((b, "error", server_detail(exc, b)))
            else:
                results.append((b, "clean", ""))
    finally:
        cur.execute("SET PARSEONLY OFF")
    return results


class WrongTarget(Exception):
    """The connection is not to the server or database the caller named."""


# SERVERPROPERTY returns sql_variant, which not every ODBC client can read.
TARGET_SQL = ("SELECT CAST(SERVERPROPERTY('ServerName') AS nvarchar(256)), "
              "DB_NAME()")


def confirm_target(cur, expect_server, database):
    """Ask the server who it is. Raises WrongTarget, or returns one line of text.

    An alias, a DNS record or a listener can point --server at another machine,
    and the connection then succeeds.
    """
    cur.execute(TARGET_SQL)
    server_now, database_now = cur.fetchone()
    for flag, want, got in (("--expect-server", expect_server, server_now),
                            ("--database", database, database_now)):
        if want and want.lower() != str(got).lower():
            raise WrongTarget("the connection reached %s, but %s is %s"
                              % (ascii_safe(str(got)), flag, ascii_safe(want)))
    return "connected to server %s, database %s" % (
        ascii_safe(str(server_now)), ascii_safe(str(database_now)))


MODULE_SQL = ("SELECT OBJECT_ID(o.n), OBJECT_DEFINITION(OBJECT_ID(o.n)) "
              "FROM (SELECT CAST(? AS nvarchar(600)) AS n) AS o")


def server_changes(cur, modules, deployed):
    """[(batch, name, reason)] for each module this script would overwrite blind.

    deployed is {lower-case name: [text, ...]} from the last deployed script.
    """
    found = []
    for b, name, text in modules:
        cur.execute(MODULE_SQL, name)
        object_id, definition = cur.fetchone()
        if object_id is None:
            continue
        if definition is None:
            found.append((b, name, "the server does not show its text (it is "
                                   "encrypted, or this login may not see it)"))
            continue
        try:
            module = module_of(definition)
        except ValueError:
            module = None
        old = deployed.get(name.lower())
        if module and (module[1] == text or module[1] in (old or ())):
            continue
        found.append((b, name, "it is on the server but not in the last "
                               "deployed script" if old is None else
                               "its text on the server is not the last "
                               "deployed text"))
    return found


def format_changes(changes):
    rows = ["  %s: CHANGED ON THE SERVER: %s: %s" % (
        batch_label(b), ascii_safe(name), reason) for b, name, reason in changes]
    rows.append("\n%d object(s) would lose what is on the server. No batch was "
                "run. Copy each change into the script, or deploy without "
                "--last-deployed to overwrite it." % len(changes))
    return "\n".join(rows)


def run_batches(cur, err, batches):
    """Execute for real. Stops at the first failure.

    Returns (executed, failure). failure is None or (batch, run_number, detail).
    Each result set is drained with nextset(): pyodbc documents nextset() as the
    way to reach later result sets, and the loop reaches an error raised there.
    """
    executed = 0
    for b in batches:
        if b.empty:
            continue
        for run in range(1, b.repeat + 1):
            try:
                cur.execute(b.text)
                while cur.nextset():
                    pass
            except err as exc:
                return executed, (b, run, server_detail(exc, b))
        executed += 1
    return executed, None


def _connect_pyodbc(conn_string):
    """Returns (connection, driver Error class). autocommit: no wrapping transaction."""
    try:
        import pyodbc
    except ImportError:
        raise RuntimeError("pyodbc is not installed (pip install pyodbc)")
    return pyodbc.connect(conn_string, autocommit=True), pyodbc.Error


# ------------------------------------------------------------ command line

class UsageError(Exception):
    pass


def _unknown_message(extra):
    """Name the unknown flags. Never echo a value: it may be a password."""
    names = []
    hidden = 0
    for item in extra:
        name = item.split("=", 1)[0]
        if _FLAG_NAME_RE.match(name):
            names.append(name)
        else:
            hidden += 1
    if hidden:
        names.append("(%d more not shown, in case one is a secret)" % hidden)
    return "unrecognized arguments: " + " ".join(names)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        if "ignored explicit argument" in message:    # would echo the value
            message = message.split(":", 1)[0] + " takes no value"
        raise UsageError(message)

    def parse_args(self, argv=None):
        args, extra = self.parse_known_args(argv)
        if extra:
            raise UsageError(_unknown_message(extra))
        return args


def _parser():
    ap = _Parser(
        prog="sqldeploy.py",
        allow_abbrev=False,
        add_help=False,
        description="Preview a T-SQL deploy script one GO batch at a time, "
                    "then run it only on --apply.",
        epilog="Nothing is written without --apply. Unknown arguments and "
               "abbreviated flags are refused. -h or --help is read only "
               "as the sole argument.",
    )
    ap.add_argument("path", nargs="?", help="the .sql file")
    ap.add_argument("--server", help="SQL Server host or host\\instance")
    ap.add_argument("--database", help="database to run in")
    ap.add_argument("--expect-server", dest="expect_server",
                    help="the name the server must report for itself, such as "
                         "HOST or HOST\\instance; any other name is refused")
    ap.add_argument("--odbc-driver", dest="odbc_driver",
                    default=DEFAULT_ODBC_DRIVER,
                    help="ODBC driver name (default %s)" % DEFAULT_ODBC_DRIVER)
    ap.add_argument("--trust-server-certificate", action="store_true",
                    dest="trust_server_certificate",
                    help="skip server certificate validation (default off)")
    ap.add_argument("--allow-dynamic", action="store_true",
                    dest="allow_dynamic",
                    help="accept batches that run EXEC('...') or "
                         "sp_executesql text, which the parse check cannot "
                         "read (default off)")
    ap.add_argument("--last-deployed", dest="last_deployed", metavar="OLD.sql",
                    help="the script as it was last deployed; refuse when a "
                         "procedure, view, function or trigger on the server "
                         "is neither the old text nor the new one")
    ap.add_argument("--split-only", action="store_true", dest="split_only",
                    help="list the batches and exit; never connects")
    ap.add_argument("--apply", action="store_true",
                    help="parse every batch, then run them (default: preview)")
    ap.add_argument("--self-test", action="store_true", dest="self_test",
                    help="run the offline assertions and exit")
    return ap


def _validate(args):
    if args.self_test:
        return
    if not args.path:
        raise UsageError("a .sql file path is required (or use --self-test)")
    if args.split_only:
        if args.apply:
            raise UsageError("--split-only never connects, so it cannot "
                             "be combined with --apply")
        if (args.server or args.database or args.expect_server
                or args.last_deployed is not None):
            raise UsageError("--split-only never connects; drop --server, "
                             "--database, --expect-server and --last-deployed")
        return
    if not (args.server and args.database):
        raise UsageError("--server and --database are required unless "
                         "--split-only is given")
    try:
        args.conn_string = build_conn_string(
            args.server, args.database, args.odbc_driver,
            args.trust_server_certificate)
    except ValueError as exc:
        raise UsageError(str(exc))


def _read_script(path):
    """The text of a script file. Raises UsageError, which names the file."""
    try:
        with open(path, "rb") as handle:
            return decode_sql(handle.read())
    except (OSError, ValueError) as exc:
        hint = ("; save the file as UTF-8 and run again"
                if isinstance(exc, UnicodeDecodeError) else "")
        raise UsageError("cannot read %s: %s%s" % (
            ascii_safe(path), one_line(exc, DETAIL_WIDTH), hint))


def _read_deployed(path):
    """{lower-case name: [text, ...]} of the modules in the last deployed script."""
    batches, problems = split_script(_read_script(path))
    if problems:
        raise UsageError("cannot split %s: line %d: %s"
                         % ((ascii_safe(path),) + problems[0]))
    deployed = {}
    try:
        for _, name, text in modules_in(batches):
            deployed.setdefault(name.lower(), []).append(text)
    except ValueError as exc:
        raise UsageError("cannot use %s: %s" % (ascii_safe(path), exc))
    return deployed


def _fail(code, message):
    print("error: %s" % message, file=sys.stderr)
    return code


def main(argv=None, connect=None):
    argv = sys.argv[1:] if argv is None else argv
    # argparse would read -hFOO as -h and exit 0 with --apply on the line, so
    # the help flags are matched here and nowhere else.
    if argv in (["-h"], ["--help"]):
        _parser().print_help()
        return EXIT_OK
    try:
        args = _parser().parse_args(argv)
        _validate(args)
    except UsageError as exc:
        return _fail(EXIT_USAGE, exc)
    if args.self_test:
        return self_test()

    try:
        text = _read_script(args.path)
        deployed = (None if args.last_deployed is None
                    else _read_deployed(args.last_deployed))
    except UsageError as exc:
        return _fail(EXIT_USAGE, exc)

    batches, problems = split_script(text)
    runnable = [b for b in batches if not b.empty]
    print("%s: %d batch(es), %d with statements" % (
        ascii_safe(args.path), len(batches), len(runnable)))
    for number, message in problems:
        print("  line %d: REFUSED: %s" % (number, message))
    if problems:
        print("\nnothing was sent to any server.")
        return EXIT_REFUSED
    if not runnable:
        print("\nthe script has no statements. Nothing to do.")
        return EXIT_REFUSED

    if args.split_only:
        print("\n".join(format_split(batches)))
        print("\nSPLIT ONLY - no connection was made.")
        return EXIT_OK

    dynamic = [b for b in runnable if b.dynamic]
    if dynamic and not args.allow_dynamic:
        for b in dynamic:
            print("  %s: REFUSED: it runs text built from a string, EXEC "
                  "with a parenthesis or a string, or sp_executesql. SET "
                  "PARSEONLY does not read that text, so a typo in it "
                  "would pass the check and fail during --apply, after "
                  "earlier batches are committed" % batch_label(b))
        print("\nnothing was sent to any server. Run again with "
              "--allow-dynamic if you accept that risk.")
        return EXIT_REFUSED

    try:
        modules = [] if deployed is None else modules_in(runnable)
    except ValueError as exc:
        print("  REFUSED: --last-deployed cannot check %s" % exc)
        print("\nnothing was sent to any server.")
        return EXIT_REFUSED

    connect = connect or _connect_pyodbc
    value, problem, _ = _with_connection(
        connect, args.conn_string,
        lambda cur, err: (confirm_target(cur, args.expect_server, args.database),
                          parse_check(cur, err, batches),
                          server_changes(cur, modules, deployed)))
    if problem:
        return _fail(EXIT_CONNECT, "no batch was run: %s" % problem)

    target, results, changes = value
    print(target)
    print("\n".join(format_check(results)))
    bad = len([r for r in results if r[1] == "error"])
    if bad:
        print("\n%d batch(es) failed to parse. Nothing was written." % bad)
        return EXIT_REFUSED
    if changes:
        print(format_changes(changes))
        return EXIT_REFUSED
    if deployed is not None:
        print("  %d object(s) checked: none was changed on the server"
              % len(modules))
    if not args.apply:
        print("\nCHECK MODE - nothing was written. Re-run with --apply to "
              "deploy.")
        return EXIT_OK
    return _apply(args, connect, batches, modules, deployed)


_CAUGHT = (Exception, KeyboardInterrupt)


def _problem_text(exc):
    return one_line(exc, DETAIL_WIDTH) or exc.__class__.__name__


def _close(conn):
    """Close, and report a failure to stderr. A close error must not hide the verdict."""
    try:
        conn.close()
    except Exception as exc:
        print("warning: closing the connection failed: %s" %
              _problem_text(exc), file=sys.stderr)


def _with_connection(connect, conn_string, work):
    """Open a connection, run work(cursor, Error), always close it.

    Returns (value, problem, opened). problem is None or one line of text. A
    driver raises its own classes, none of which is a base we can name before
    pyodbc is imported, so every Exception is caught here, and Ctrl+C too.
    """
    try:
        conn, err = connect(conn_string)
    except _CAUGHT as exc:
        return None, _problem_text(exc), False
    try:
        return work(conn.cursor(), err), None, True
    except _CAUGHT as exc:
        return None, _problem_text(exc), True
    finally:
        _close(conn)


def run_and_count(cur, err, batches):
    """run_batches, then ask the server how many transactions are still open.

    Returns (executed, failure, open_trans). open_trans is None after a failure.
    """
    executed, failure = run_batches(cur, err, batches)
    if failure:
        return executed, failure, None
    cur.execute("SELECT @@TRANCOUNT")
    return executed, None, cur.fetchone()[0]


def _tran_note(batches, upto):
    """A sentence when a batch up to index upto holds BEGIN TRANSACTION, else ''."""
    found = [str(b.index) for b in batches if b.tran and b.index <= upto]
    if not found:
        return ""
    return ("batch(es) %s contain BEGIN TRANSACTION. A batch inside a "
            "transaction that never reached COMMIT is not committed, so the "
            "counts above may be too high. The connection was closed, which "
            "ends the session. Check the server." % ", ".join(found))


def _apply(args, connect, batches, modules, deployed):
    def work(cur, err):
        # Again, because this is a new connection and an alias can move.
        try:
            confirm_target(cur, args.expect_server, args.database)
        except WrongTarget as exc:
            return exc
        # Again, because someone can change a module after the first look.
        changes = server_changes(cur, modules, deployed)
        if changes:
            return format_changes(changes)
        return run_and_count(cur, err, batches)

    value, problem, opened = _with_connection(connect, args.conn_string, work)
    if isinstance(value, WrongTarget):
        problem, opened = _problem_text(value), False
    if isinstance(value, str):
        print(value)
        return EXIT_REFUSED
    if problem and not opened:
        return _fail(EXIT_CONNECT, "no batch was run: %s" % problem)
    if problem:
        print("\nstopped by an unexpected error; some batches may already "
              "have run and are committed (autocommit): %s" % problem)
        note = _tran_note(batches, len(batches))
        if note:
            print(note)
        return EXIT_APPLY_FAILED
    executed, failure, open_trans = value
    if failure:
        b, run, detail = failure
        print("\n%s FAILED on run %d: %s\n      %s" % (
            batch_label(b), run, b.summary, detail))
        print("%d earlier batch(es) already ran and are committed "
              "(autocommit). Nothing rolls back." % executed)
        if run > 1:
            print("Runs 1 to %d of this batch also ran and are committed."
                  % (run - 1))
        print("The failing run may also have changed data before it stopped.")
        note = _tran_note(batches, b.index)
        if note:
            print(note)
        return EXIT_APPLY_FAILED
    if open_trans:
        print("\nDEPLOY INCOMPLETE - %d batch(es) executed, but %d "
              "transaction(s) were still open at the end (a missing COMMIT?). "
              "The connection was closed, which ends the session. The tool "
              "did not confirm what the server kept. Check the server."
              % (executed, open_trans))
        return EXIT_APPLY_FAILED
    print("\nDEPLOY OK - %d batch(es) executed." % executed)
    return EXIT_OK


# ------------------------------------------------------------ self-test

class _FakeError(Exception):
    pass


class _FakeCursor(object):
    """Stands in for a DB-API cursor.

    BADSYNTAX raises at parse and at run. RUNFAIL raises only when the batch
    really runs. FAILRUN2 raises on the second real run. MULTI gives one extra
    result set. DUPKEY raises a duplicate key message that holds the key value
    in parentheses, as Msg 2627 does. NEXTFAIL raises from nextset. LONGERR raises a 500 character
    message. LITERALERR raises a message that repeats a string literal. CTRLC
    raises KeyboardInterrupt when the batch really runs.

    targets is a list of (server, database) answers, one per connection. The
    last one repeats. modules is a list of {delimited name: server text}
    answers in the same way; None as a text is a hidden one.
    """

    def __init__(self, log, fail_on=False, fail_off=False, fail_count=False,
                 targets=None, modules=None):
        self.log = log
        self.targets = targets
        self.modules = modules.pop(0) if modules and len(modules) > 1 else (
            modules or [{}])[0]
        self.row = None
        self.fail_count = fail_count
        self.trancount = 0
        self.parseonly = False
        self.fail_on = fail_on
        self.fail_off = fail_off
        self.pending = 0
        self.runs = 0

    def execute(self, sql, *params):
        if sql == MODULE_SQL:
            name = params[0]
            self.row = (7 if name in self.modules else None,
                        self.modules.get(name))
        elif sql == "SET PARSEONLY ON":
            if self.fail_on:
                raise _FakeError("permission denied")
            self.parseonly = True
            self.log.append(("flag", "on"))
        elif sql == "SELECT @@TRANCOUNT":
            if self.fail_count:
                raise _FakeError("count failed")
            self.row = (self.trancount,)
        elif sql == TARGET_SQL:
            self.row = (self.targets.pop(0) if len(self.targets) > 1
                        else self.targets[0])
        elif sql == "SET PARSEONLY OFF":
            if self.fail_off:
                raise _FakeError("connection lost")
            self.parseonly = False
            self.log.append(("flag", "off"))
        else:
            kind = "parse" if self.parseonly else "exec"
            self.log.append((kind, sql))
            if "BADSYNTAX" in sql:
                raise _FakeError("Incorrect syntax near 'BADSYNTAX'.")
            if "RUNFAIL" in sql and not self.parseonly:
                raise _FakeError("run-time failure")
            if "LONGERR" in sql:
                raise _FakeError("x" * 500)
            if "DUPKEY" in sql and not self.parseonly:
                raise _FakeError("Violation of PRIMARY KEY constraint 'PK_cfg'. "
                                 "Cannot insert duplicate key in object 'dbo.cfg'. "
                                 "The duplicate key value is (Sup3rS3cret!x). (2627)")
            if "LITERALERR" in sql:
                raise _FakeError("Incorrect syntax near 'Sup3rS3cret!x'.")
            if "FAILRUN2" in sql and not self.parseonly:
                self.runs += 1
                if self.runs == 2:
                    raise _FakeError("second run failed")
            if "CTRLC" in sql and not self.parseonly:
                raise KeyboardInterrupt()
            if "BOOMPARSE" in sql:
                raise RuntimeError("not a driver error")
            if "BOOMRUN" in sql and not self.parseonly:
                raise RuntimeError("not a driver error")
            if not self.parseonly:
                if "BEGIN TRAN" in sql:
                    self.trancount += 1
                if "COMMIT" in sql:
                    self.trancount = 0
            self.pending = 1 if "MULTI" in sql or "NEXTFAIL" in sql else 0
            self.next_sql = sql

    def fetchone(self):
        return self.row

    def nextset(self):
        if self.pending:
            self.pending = 0
            if "NEXTFAIL" in self.next_sql:
                raise _FakeError("error in a later statement")
            return True
        return False


class _FakeConn(object):
    def __init__(self, log, fail_close=False, **kw):
        self.log = log
        self.kw = kw
        self.fail_close = fail_close
        self.closed = False

    def cursor(self):
        return _FakeCursor(self.log, **self.kw)

    def close(self):
        if self.fail_close:
            raise _FakeError("close failed")
        self.closed = True


def _fake_connect(log, conns, fail_connect=False, **kw):
    def connect(conn_string):
        conns.append(conn_string)
        if fail_connect:
            raise _FakeError("server not found")
        if "targets" not in kw:     # a plain fake is the server it was asked for
            kw["targets"] = [re.search("SERVER=([^;]*);DATABASE=([^;]*)",
                                       conn_string).groups()]
        conn = _FakeConn(log, **kw)
        conns.append(conn)
        return conn, _FakeError
    return connect


class _Checker(object):
    """The assertion harness. self_test() also tests it, so it can report red."""

    def __init__(self):
        self.passed = 0
        self.failed = []

    def check(self, cond, label):
        if cond:
            self.passed += 1
            print("PASS  %s" % label)
        else:
            self.failed.append(label)
            print("FAIL  %s" % label)

    def raises(self, fn, label):
        try:
            fn()
        except ValueError:
            self.check(True, label)
        except Exception as exc:
            self.check(False, "%s (wrong exception %r)" % (label, exc))
        else:
            self.check(False, "%s (no error raised)" % label)

    def report(self):
        print("-" * 68)
        total = self.passed + len(self.failed)
        if self.failed:
            print("%d assertions, %d failed" % (total, len(self.failed)))
            for item in self.failed:
                print("  FAILED: %s" % item)
            return 1
        print("%d assertions, 0 failed" % total)
        return 0


def self_test():
    """Assertions over the split, the parse-first rule and the argument refusal.

    No SQL Server, no ODBC, no network. A fake cursor stands in for the driver.
    """
    harness = _Checker()
    check = harness.check
    raises = harness.raises

    def run(argv, connect=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv, connect)
        return code, out.getvalue(), err.getvalue()

    def kinds(log, kind):
        return [item for item in log if item[0] == kind]

    print("sqldeploy self-test: no SQL Server, no ODBC, no network")
    print("-" * 68)

    # ---- the splitter
    b, p = split_script("SELECT 1\nGO\nSELECT 2\nGO\n")
    check([x.text for x in b] == ["SELECT 1\n", "SELECT 2\n"] and not p,
          "two GO batches split into two")
    check([(x.first_line, x.last_line) for x in b] == [(1, 1), (3, 3)],
          "each batch records its own line range")
    b, p = split_script("SELECT 1\ngo\nSELECT 2")
    check(len(b) == 2 and not p, "lowercase go splits and a final batch needs no GO")
    b, p = split_script("SELECT 1\n  GO  \nSELECT 2\n")
    check(len(b) == 2 and not p, "indented GO with trailing spaces splits")
    b, p = split_script("SELECT 1\nGO -- done\nSELECT 2\n")
    check(len(b) == 2 and not p, "GO with a trailing -- comment splits")
    b, p = split_script("SELECT 1\nGO 3\nSELECT 2\n")
    check(b[0].repeat == 3 and b[1].repeat == 1 and not p,
          "GO 3 repeats the batch before it three times")
    b, p = split_script("SELECT 1\nGO 2 -- twice\n")
    check(b[0].repeat == 2 and not p, "GO count followed by a comment is read")
    b, p = split_script("GO\nGO\n\nGO\nSELECT 1\n")
    check(len(b) == 1 and b[0].first_line == 5, "empty batches between GO lines are dropped")
    b, p = split_script("")
    check(b == [] and not p, "an empty script has no batches")
    b, p = split_script("GOTO done\nSELECT 1\n")
    check(len(b) == 1 and not p, "GOTO at the start of a line is not GO")
    b, p = split_script("SELECT 1 AS GO_1\nGO5\n")
    check(len(b) == 1 and not p, "GO_1 and GO5 are not GO")
    b, p = split_script("SELECT 1 GO\nSELECT 2\n")
    check(len(b) == 1 and len(p) == 1 and p[0][0] == 1 and "GO follows code" in p[0][1],
          "GO after a statement on the same line is REFUSED, not run as text  <-- pinned defect")
    b, p = split_script("SELECT 1 GO;\nSELECT 2\nGO\n")
    check(len(p) == 1 and p[0][0] == 1 and "GO follows code" in p[0][1],
          "GO followed by a semicolon after code on the same line is REFUSED  <-- pinned defect")
    b, p = split_script("SELECT 1 GO 2;\nSELECT 2\nGO\n")
    check(len(p) == 1 and p[0][0] == 1 and "GO follows code" in p[0][1],
          "GO with a count and a semicolon after code is REFUSED  <-- pinned defect")
    for case, mid in enumerate(("SELECT x FROM dbo.t GO DROP TABLE dbo.victim\n",
                "SELECT 1 GO SELECT 2\n",
                "SELECT 1 /* c */ GO DROP TABLE dbo.victim\n",
                "SELECT 1; GO SELECT 2\n"), 1):
        b, p = split_script(mid)
        check(len(p) == 1 and p[0][0] == 1 and "GO follows code" in p[0][1],
              "GO in the middle of a line before more code is REFUSED, case %d  <-- pinned defect"
              % case)
    b, p = split_script("SELECT 1 FROM dbo.go_t, dbo.go\nSELECT [go] FROM t\n")
    check(len(b) == 1 and not p, "dbo.go and [go] mid-line are not GO")
    b, p = split_script("SELECT 1 /* c */ GO\nDROP TABLE dbo.victim\nGO\n")
    check(len(p) == 1 and p[0][0] == 1,
          "GO after a block comment on a code line is REFUSED  <-- pinned defect")
    b, p = split_script("SELECT 1\n/* c */ GO\nDROP TABLE dbo.victim\nGO\n")
    check(len(p) == 1 and p[0][0] == 2,
          "GO after a leading comment is REFUSED  <-- pinned defect")
    b, p = split_script("SELECT 1 /* a\nb */ GO\nGO\n")
    check(len(p) == 1 and p[0][0] == 2, "GO after the end of a multi-line comment is REFUSED")
    for label, opener, closer in (("single-quoted literal", "'", "'"),
                                  ("double-quoted name", '"', '"'),
                                  ("bracketed name", "[", "]")):
        script = "SELECT %sa\nb%s GO\nSELECT 2\nGO\n" % (opener, closer)
        b, p = split_script(script)
        check(len(p) == 1 and p[0][0] == 2 and "GO follows code" in p[0][1],
              "GO after a multi-line %s closes on its line is REFUSED  <-- pinned defect" % label)
        b, p = split_script(script.replace("\n", "\r\n"))
        check(len(p) == 1 and p[0][0] == 2,
              "the same GO after a multi-line %s is REFUSED with CRLF line ends  <-- pinned defect" % label)
    b, p = split_script("SELECT 'a\nb' AS x\nGO\n")
    check(not p and len(b) == 1, "a literal that closes on its own line with no GO after it is clean")
    b, p = split_script("SELECT * FROM dbo.go\nGO\nSELECT 1 AS [go], 'x GO'\nGO\nSELECT 'a\n b GO'\nGO\n")
    check(not p and len(b) == 3,
          "go as a dotted name, a bracketed name or inside a literal is not GO")
    b, p = split_script("SELECT 1\r\nGO\r\nSELECT 2\r\n")
    check([x.text for x in b] == ["SELECT 1\r\n", "SELECT 2\r\n"],
          "CRLF line endings split and are kept in the batch text")
    b, p = split_script("SELECT 'a\r\nb'\r\nGO\r\n")
    check(b[0].text == "SELECT 'a\r\nb'\r\n",
          "a CRLF inside a string literal is sent unchanged  <-- pinned defect")
    b, p = split_script("SELECT 'a\x0cb'\nGO\nSELECT 2\n")
    check(len(b) == 2 and b[0].last_line == 1,
          "a form feed is not a line break  <-- pinned defect")
    b, p = split_script("SELECT 1\rGO\rSELECT 2\r")
    check([x.text for x in b] == ["SELECT 1\r", "SELECT 2\r"],
          "a bare CR counts as a line break and stays in the batch text")
    for word in ("GO@x", "GO#x", "GO$x"):
        b, p = split_script("SELECT 1\n%s\n" % word)
        check(len(b) == 1 and not p, "%s is not GO" % word)
    b, p = split_script("SELECT 1\nGO 2\nSELECT 2\nGO 10000\n")
    check(b[0].repeat == 2 and b[1].repeat == 10000 and not p,
          "a GO count up to the limit is read")
    for text, label in (("SELECT 1\nGO 10001\n", "10001"),
                        ("SELECT 1\nGO 99999999999\n", "an 11 digit count"),
                        ("SELECT 1\nGO " + "9" * 5000 + "\n", "a 5000 digit count")):
        b, p = split_script(text)
        check(len(p) == 1 and "no larger than" in p[0][1] and b[0].repeat == 1,
              "GO %s is REFUSED, not run that many times  <-- pinned defect" % label)
    b, p = split_script("SELECT 1\nGO \u0661\n")
    check(len(p) == 1 and "malformed" in p[0][1],
          "an Arabic-Indic digit count is REFUSED as malformed")

    # ---- GO that is not a separator, or is not certain
    b, p = split_script("/*\nGO\n*/\nSELECT 1\nGO\n")
    check(len(p) == 1 and p[0][0] == 2,
          "a GO line inside a block comment is REFUSED  <-- pinned defect")
    b, p = split_script("SELECT '\nGO\n'\nGO\n")
    check(len(p) == 1 and p[0][0] == 2,
          "a GO line inside a string literal is REFUSED  <-- pinned defect")
    b, p = split_script("SELECT [a\nGO\nb]\nGO\n")
    check(len(p) == 1, "a GO line inside a bracketed name is REFUSED")
    b, p = split_script("-- GO\nSELECT 1\nGO\n")
    check(len(b) == 1 and not p, "GO inside a line comment is not seen as GO")
    b, p = split_script("SELECT 1 -- it's /* here\nGO\nSELECT 2\n")
    check(len(b) == 2 and not p, "a quote or /* inside a line comment opens nothing")
    b, p = split_script("SELECT 'it''s'\nGO\nSELECT 2\n")
    check(len(b) == 2 and not p, "a doubled quote stays inside the string")
    b, p = split_script("SELECT [a]]b]\nGO\nSELECT 2\n")
    check(len(b) == 2 and not p, "a doubled ] stays inside the bracketed name")
    b, p = split_script("SELECT [a]\nGO\nSELECT 2\n")
    check(len(b) == 2 and not p, "a closed bracketed name ends cleanly")
    b, p = split_script('SELECT "a b"\nGO\nSELECT 2\n')
    check(len(b) == 2 and not p, "a double-quoted name is read as a name")
    b, p = split_script("SELECT [a]]\nGO\nb]\nGO\n")
    check(len(p) == 1 and p[0][0] == 2,
          "a GO line after an escaped ]] stays inside the bracketed name  <-- pinned defect")
    b, p = split_script('SELECT "a\nGO\nb"\nGO\n')
    check(len(p) == 1 and p[0][0] == 2,
          "a GO line inside a double-quoted name is REFUSED  <-- pinned defect")
    b, p = split_script("SELECT 'open\n")
    check(len(p) == 1 and "unclosed" in p[0][1],
          "a string left open at the end with no GO is REFUSED  <-- pinned defect")

    # ---- nested comments: the Microsoft block-comment page documents nesting
    b, p = split_script("/* a /* b */ c */\nSELECT 1\nGO\n")
    check(len(b) == 1 and not p, "a nested block comment closes only at the outer */")
    b, p = split_script("/*\nSELECT @c = '/*';\n*/\nSELECT 1\nGO\n")
    check(p and "unclosed" in p[-1][1],
          "the documented unclosed nested comment example is REFUSED  <-- pinned defect")
    b, p = split_script("/*\nSELECT @c = '/*';\n*/ */\nSELECT 1\nGO\n")
    check(len(b) == 1 and not p, "the documented workaround script splits cleanly")
    b, p = split_script("/* open\nSELECT 1\n")
    check(len(p) == 1, "a comment left open at the end is REFUSED")
    b, p = split_script("SELECT 'open\nGO\n")
    check(len(p) >= 1, "a string left open at the end is REFUSED")
    b, p = split_script("/* a */ SELECT 1 /* b */\nGO\n")
    check(len(b) == 1 and b[0].summary == "SELECT 1" and not p,
          "inline block comments are blanked in the summary")

    # ---- malformed GO
    for text, label in (("SELECT 1\nGO;\n", "GO;"),
                        ("SELECT 1\nGO foo\n", "GO followed by a word"),
                        ("SELECT 1\nGO /* x */\n", "GO followed by a block comment"),
                        ("SELECT 1\nGO 2 3\n", "GO with two counts")):
        b, p = split_script(text)
        check(len(p) == 1 and "malformed" in p[0][1],
              "%s is REFUSED as a malformed GO" % label)
    b, p = split_script("SELECT 1\nGO 0\n")
    check(len(p) == 1 and "positive" in p[0][1], "GO 0 is REFUSED: the count must be positive")

    # ---- things this tool will not run
    b, p = split_script("SET PARSEONLY OFF\nGO\nDROP TABLE t\nGO\n")
    check(len(p) == 1 and "PARSEONLY" in p[0][1],
          "a script that sets PARSEONLY is REFUSED  <-- pinned defect")
    for text, label in (("set parseonly off\nGO\n", "lowercase"),
                        ("SET\tPARSEONLY\tOFF\nGO\n", "tab separated"),
                        ("SET\r\nPARSEONLY\r\nOFF\r\nGO\r\n", "CRLF separated"),
                        ("SET PARSEONLY", "at the end of the file"),
                        ("SELECT [x]]'y]\nSET PARSEONLY OFF\nGO\n", "after an escaped ]] in a name")):
        b, p = split_script(text)
        check(len(p) == 1 and "PARSEONLY" in p[0][1],
              "SET PARSEONLY %s is REFUSED  <-- pinned defect" % label)
    b, p = split_script("-- SET PARSEONLY OFF\nSELECT 'parseonly'\nGO\n")
    check(not p, "PARSEONLY in a comment or a string is not a problem")
    for name in ("NOEXEC", "noexec", "FMTONLY", "SHOWPLAN_ALL", "SHOWPLAN_TEXT",
                 "SHOWPLAN_XML", "IMPLICIT_TRANSACTIONS"):
        b, p = split_script("SET %s ON\nGO\nCREATE TABLE t (a int)\nGO\n" % name)
        check(len(p) == 1 and name.upper() in p[0][1],
              "SET %s is REFUSED  <-- pinned defect" % name)
    b, p = split_script("SELECT 'SET NOEXEC ON' -- SET NOEXEC ON\nGO\n")
    check(not p, "NOEXEC in a comment or a string is not a problem")
    b, p = split_script("SELECT noexec FROM t\nGO\n")
    check(not p, "NOEXEC that is not preceded by SET is not a problem")
    b, p = split_script("BEGIN TRY\nSELECT 1\nEND TRY\nBEGIN CATCH\nSELECT 2\nEND CATCH\nGO\nBEGIN\n  TRAN\nGO\n")
    check([x.tran for x in b] == [False, True],
          "BEGIN TRY is not a transaction and BEGIN with TRAN on the next line is")
    b, p = split_script("begin distributed transaction\nGO\nSELECT 'begin tran'\nGO\n")
    check([x.tran for x in b] == [True, False] and not p,
          "BEGIN DISTRIBUTED TRANSACTION is flagged and a literal is not")
    b, p = split_script(":setvar x 1\nSELECT 1\nGO\n")
    check(len(p) == 1 and "sqlcmd" in p[0][1], "a sqlcmd directive is REFUSED")
    b, p = split_script("SELECT 1\n:r other.sql\nGO\n")
    check(len(p) == 1 and "sqlcmd" in p[0][1],
          "a directive on the second line of a batch is REFUSED  <-- pinned defect")
    b, p = split_script("SELECT 1\n   :setvar x 1\nGO\n")
    check(len(p) == 1 and "sqlcmd" in p[0][1], "an indented directive is REFUSED")
    b, p = split_script("SELECT '\n:x\n'\nGO\n")
    check(not p, "a line inside a string that starts with a colon is not a directive")
    b, p = split_script("SELECT 1\n::fn_x()\nGO\n")
    check(not p, "a :: function call is not a sqlcmd directive")
    b, p = split_script("CREATE DATABASE [$(DbName)]\nGO\n")
    check(len(p) == 1 and "variable" in p[0][1] and "batch 1" in p[0][1],
          "a sqlcmd variable in a bracketed name is REFUSED  <-- pinned defect")
    b, p = split_script("INSERT dbo.cfg (env) VALUES ('$(Env)')\nGO\n")
    check(len(p) == 1 and "variable" in p[0][1],
          "a sqlcmd variable in a string is REFUSED  <-- pinned defect")
    b, p = split_script("SELECT 1 -- $(Env)\nSELECT $5, '$(', '$x(y)', '$()'\nGO\n")
    check(not p, "a variable in a comment, and text that is not $(Name), is not refused")

    # ---- a stacked statement after a line comment ended by a lone CR, and
    # around bracket- and quote-delimited names. The -- page says a comment
    # ends at a carriage return, a line feed or both. The identifiers page says
    # ]] escapes a bracket, [ needs no escape and "" escapes a double quote.
    def hits(text, word):
        return [m for _, m in split_script(text)[1] if word in m]

    for text, word, label in (
            ("-- note\rSET NOEXEC ON\rGO\rSELECT 1\rGO\r", "NOEXEC", "a lone CR"),
            ("SELECT 1 -- note\rSET NOEXEC ON\rGO\r", "NOEXEC", "a lone CR after code"),
            ("-- note\r\nSET NOEXEC ON\r\nGO\r\n", "NOEXEC", "CRLF"),
            ("-- note\nSET NOEXEC ON\nGO\n", "NOEXEC", "LF"),
            ("-- a\r-- b\rSET PARSEONLY OFF\rGO\r", "PARSEONLY", "two lone CR comments"),
            ("GO -- done\rSET NOEXEC ON\rGO\r", "NOEXEC", "a lone CR after GO")):
        check(len(hits(text, word)) == 1,
              "SET after a line comment ended by %s is REFUSED  <-- pinned defect" % label)
    b, p = split_script("-- note\rBEGIN TRAN\rGO\r")
    check([x.tran for x in b] == [True],
          "BEGIN TRAN after a lone CR comment is seen  <-- pinned defect")
    b, p = split_script("-- note\r:r other.sql\rGO\r")
    check(len(p) == 1 and "sqlcmd" in p[0][1],
          "a directive after a lone CR comment is REFUSED  <-- pinned defect")
    b, p = split_script("-- note\rSELECT 1\rGO\r")
    check(b[0].summary == "SELECT 1" and (b[0].first_line, b[0].last_line) == (1, 2),
          "the summary skips a comment ended by a lone CR")
    b, p = split_script("SELECT 1 -- note\rGO\rSELECT 2\r")
    check(len(b) == 2 and not p, "GO after a lone CR comment splits")
    b, p = split_script("SELECT 1\r-- note\rGO 2\r")
    check(b[0].repeat == 2 and not p, "a GO count after a lone CR comment is read")
    for sep in ("\u2028", "\u2029", "\x85", "\x0b", "\x0c"):
        check(not hits("-- note%sSET NOEXEC ON\nGO\n" % sep, "NOEXEC"),
              "U+%04X does not end a -- comment: only CR and LF do" % ord(sep))
    check(not hits("-- SET NOEXEC ON\rSELECT 1\rGO\r", "NOEXEC"),
          "SET inside a comment on the same line is not a problem")
    for text, label in (("SELECT [a -- b\rSET NOEXEC ON]\rGO\r", "a bracketed name"),
                        ("SELECT '-- b\rSET NOEXEC ON'\rGO\r", "a string"),
                        ('SELECT "-- b\rSET NOEXEC ON"\rGO\r', "a double-quoted name")):
        check(not hits(text, "NOEXEC"), "-- and a lone CR inside %s open no comment" % label)

    for text, label in (
            ("SELECT [a]; SET NOEXEC ON\nGO\n", "a closed bracketed name"),
            ("SELECT [a]]]; SET NOEXEC ON\nGO\n", "a bracketed name that ends in ]]]"),
            ("SELECT [a[b]; SET NOEXEC ON\nGO\n", "a [ inside a bracketed name"),
            ("SELECT [a--b]; SET NOEXEC ON\nGO\n", "-- inside a bracketed name"),
            ("SELECT [a/*b]; SET NOEXEC ON\nGO\n", "/* inside a bracketed name"),
            ("SELECT [it's]; SET NOEXEC ON\nGO\n", "a quote inside a bracketed name"),
            ('SELECT "a""b"; SET NOEXEC ON\nGO\n', "a doubled double quote"),
            ('SELECT "a--b"; SET NOEXEC ON\nGO\n', "-- inside a double-quoted name"),
            ('SELECT "a[b"; SET NOEXEC ON\nGO\n', "[ inside a double-quoted name"),
            ("SELECT 'it''s'; SET NOEXEC ON\nGO\n", "a doubled single quote"),
            ("SELECT '/*'; SET NOEXEC ON\nGO\n", "/* inside a string"),
            ("SELECT '--'; SET NOEXEC ON\nGO\n", "-- inside a string"),
            ("SELECT '['; SET NOEXEC ON\nGO\n", "[ inside a string"),
            ("/* a /* b */ c */ SET NOEXEC ON\nGO\n", "a nested comment"),
            ("/* a -- */ SET NOEXEC ON\nGO\n", "-- inside a block comment"),
            ("/* a [ ' */ SET NOEXEC ON\nGO\n", "[ and a quote inside a block comment")):
        check(len(hits(text, "NOEXEC")) == 1,
              "SET NOEXEC after %s is REFUSED  <-- pinned defect" % label)
    for text, label in (
            ("SELECT [SET NOEXEC ON]\nGO\n", "a bracketed name"),
            ("SELECT [a]]; SET NOEXEC ON]\nGO\n", "a name with an escaped ]]"),
            ('SELECT "a""; SET NOEXEC ON"\nGO\n', "a doubled double quote"),
            ("SELECT 'it''s; SET NOEXEC ON'\nGO\n", "a doubled single quote"),
            ("/* a /* b */ SET NOEXEC ON */ */\nGO\n", "a nested comment")):
        check(not hits(text, "NOEXEC"), "SET NOEXEC inside %s is not a problem" % label)
    check(len(hits("SELECT [a]; SET PARSEONLY OFF\nGO\n", "PARSEONLY")) == 1
          and not hits("SELECT [SET PARSEONLY OFF]\nGO\n", "PARSEONLY"),
          "PARSEONLY after a bracketed name is REFUSED and inside it is not")
    b, p = split_script("SELECT [a]; BEGIN TRAN\nGO\nSELECT [BEGIN TRAN]\nGO\n")
    check([x.tran for x in b] == [True, False],
          "BEGIN TRAN after a bracketed name is seen and inside it is not")
    b, p = split_script("SELECT [a\r:r x]\nGO\n")
    check(not p, "a line inside a bracketed name that starts with a colon is not a directive")

    # ---- text built from a string: SET PARSEONLY does not read it, so the
    # batch is flagged, and a refused setting inside the string is refused
    for text, label in (
            ("EXEC('SELEC 1')\nGO\n", "EXEC with a parenthesis"),
            ("exec ( N'SELEC 1' )\nGO\n", "lowercase exec with an N string"),
            ("EXECUTE N'SELEC 1'\nGO\n", "EXECUTE with an N string"),
            ("EXEC 'SELEC 1'\nGO\n", "EXEC with a string"),
            ("EXEC(@sql)\nGO\n", "EXEC of a variable"),
            ("EXEC sp_executesql N'SELEC 1'\nGO\n", "sp_executesql"),
            ("EXEC sys.sp_executesql @s\nGO\n", "a schema-qualified sp_executesql"),
            ("SELECT 1; EXEC('x')\nGO\n", "EXEC after another statement"),
            ("EXEC [sys].[sp_executesql] N'SELEC 1'\nGO\n", "a bracketed sp_executesql"),
            ("EXEC [ sp_executesql ] N'SELEC 1'\nGO\n", "a bracketed sp_executesql with spaces"),
            ("EXEC \"sys\".\"sp_executesql\" N'SELEC 1'\nGO\n", "a double-quoted sp_executesql")):
        b, p = split_script(text)
        check(b[0].dynamic and not p,
              "%s is flagged dynamic  <-- pinned defect" % label)
    for text, label in (
            ("SELECT 1\nGO\n", "a plain select"),
            ("EXEC dbo.proc1 @a = 1\nGO\n", "a stored procedure call"),
            ("EXECUTE AS USER = 'x'\nGO\n", "EXECUTE AS"),
            ("PRINT 'EXEC(x) sp_executesql'\nGO\n", "EXEC inside a literal"),
            ("SELECT 'x [sp_executesql] \"sp_executesql\"'\nGO\n", "a literal holding a name"),
            ("SELECT 1 -- EXEC('x')\nGO\n", "a comment"),
            ("SELECT EXECUTED FROM t\nGO\n", "a word that starts with EXEC")):
        check(not split_script(text)[0][0].dynamic,
              "%s is not flagged dynamic" % label)
    for text, word, label in (
            ("EXEC('SET NOEXEC ON')\nGO\n", "NOEXEC", "NOEXEC inside EXEC"),
            ("EXEC(N'SET NOCOUNT, FMTONLY ON')\nGO\n", "FMTONLY", "FMTONLY inside EXEC"),
            ("EXEC sp_executesql N'SET PARSEONLY OFF'\nGO\n", "PARSEONLY",
             "PARSEONLY inside sp_executesql"),
            ("EXEC [sys].[sp_executesql] N'SET NOEXEC ON'\nGO\n", "NOEXEC",
             "NOEXEC inside a bracketed sp_executesql"),
            ("EXEC \"sys\".\"sp_executesql\" N'SET NOEXEC ON'\nGO\n", "NOEXEC",
             "NOEXEC inside a double-quoted sp_executesql")):
        check(len(hits(text, word)) == 1,
              "%s is REFUSED  <-- pinned defect" % label)

    # ---- several options in one SET: the SET statements page documents
    # "SET QUOTED_IDENTIFIER, ANSI_NULLS ON"
    for text, word, label in (
            ("SET NOCOUNT, NOEXEC ON\nGO\n", "NOEXEC", "NOEXEC after one option"),
            ("SET XACT_ABORT, NOCOUNT, FMTONLY ON\nGO\n", "FMTONLY", "FMTONLY after two options"),
            ("set nocount ,\r\nnoexec on\r\nGO\r\n", "NOEXEC", "NOEXEC across lines in lowercase"),
            ("SET NOCOUNT, /* x */ NOEXEC ON\nGO\n", "NOEXEC", "NOEXEC after a comment"),
            ("SET NOCOUNT, SHOWPLAN_XML ON\nGO\n", "SHOWPLAN_XML", "SHOWPLAN_XML"),
            ("SET NOCOUNT, IMPLICIT_TRANSACTIONS ON\nGO\n", "IMPLICIT_TRANSACTIONS",
             "IMPLICIT_TRANSACTIONS")):
        check(len(hits(text, word)) == 1,
              "SET with several options is REFUSED: %s  <-- pinned defect" % label)
    for text, label in (("SET NOCOUNT, XACT_ABORT ON\nGO\n", "two harmless options"),
                        ("UPDATE t SET a = 1, noexec = 2\nGO\n", "a column named noexec"),
                        ("SELECT 'SET NOCOUNT, NOEXEC ON'\nGO\n", "a string")):
        check(not split_script(text)[1], "%s is not a problem" % label)

    # ---- summaries
    b, p = split_script("/* header\nDROP TABLE victim\n*/\n-- note\nCREATE TABLE t (a int)\nGO\n")
    check(b[0].summary == "CREATE TABLE t (a int)",
          "the summary skips a block-comment header whose prose has no marker")
    b, p = split_script("SELECT 1\nFROM t\nWHERE a = 1\nGO\n")
    check(batch_label(b[0]) == "batch 1 (lines 1-3)",
          "the batch label gives the first and last line of a multi-line batch")
    b, p = split_script("-- only a note\nGO\nSELECT 1\nGO\n")
    check(b[0].empty and b[0].summary == COMMENTS_ONLY and not b[1].empty,
          "a comment-only batch is marked empty")
    b, p = split_script(COMMENTS_ONLY + "\nCREATE TABLE dbo.keep (x int)\nGO\n")
    check(not b[0].empty,
          "a batch whose first line reads like the empty marker is still run  <-- pinned defect")
    b, p = split_script("SELECT " + "x" * 200 + "\nGO\n")
    check(len(b[0].summary) == SUMMARY_WIDTH, "a long first statement is cut to the summary width")
    b, p = split_script("SELECT [caf\u00e9\x1b[31m]\nGO\n")
    check(all(32 <= ord(ch) < 127 for ch in b[0].summary),
          "a non-ASCII or escape character in a summary becomes ?  <-- pinned defect")
    check(ascii_safe("a\x7fb") == "a?b" and ascii_safe("a~ b") == "a~ b",
          "DEL becomes ? and the last printable character ~ stays")
    b, p = split_script("CREATE LOGIN svc WITH PASSWORD = 'Sup3rS3cret!x'\nGO\n")
    check("Sup3rS3cret" not in b[0].summary and b[0].summary.endswith("'***'") and b[0].quoted,
          "a password literal is masked in the batch summary  <-- pinned defect")
    b, p = split_script("SELECT [it's], N'abc', \"def\", 'it''s'\nGO\n")
    check(b[0].summary == "SELECT [it's], N'***', \"***\", '***''***'",
          "bracketed names stay, each literal is masked, a doubled quote masks twice")
    b, p = split_script("SELECT 'a\nb' + x\nGO\n")
    check(b[0].summary == "SELECT '***' + x",
          "a literal that spans lines is masked as one")
    b, p = split_script("SELECT ''\nGO\nSELECT 1\nGO\n")
    check(not b[0].quoted and not b[1].quoted, "an empty literal or none is not quoted")
    b, p = split_script("CREATE LOGIN [svc] WITH PASSWORD = 0x0200A1B2C3D4E5F6 HASHED, SID = 0x1234\nGO\n")
    check(b[0].summary == "CREATE LOGIN [svc] WITH PASSWORD = *** HASHED, SID = 0x1234" and b[0].quoted,
          "a long hex literal is masked in the batch summary, a short one stays  <-- pinned defect")
    b, p = split_script("SELECT [c0x0200A1B2C3D4], c0x0200A1B2C3D4, '0x0200A1B2C3D4' 0X0200a1b2\nGO\n")
    check(b[0].summary == "SELECT [c0x0200A1B2C3D4], c0x0200A1B2C3D4, '***' ***",
          "hex inside a name or a word stays, hex after a literal is masked, the case is free")
    b, p = split_script("SELECT CAST(N'pa''ss1' AS int), \"x'y\", 'a'\"b'c\", 'it''s', [q'r], 'one''two''three'\nGO\n")
    check(b[0].apos == ("pa'ss1", "x'y", "b'c", "it's", "one'two'three"),
          "literals with an apostrophe are kept undoubled, in order, other literals and names are not")
    b, p = split_script("SELECT 'a\n   b''c'\nGO\n")
    check(b[0].apos == ("a b'c",), "a literal that spans lines is kept with its white space squeezed")
    b, p = split_script("SELECT '  Sup3r''Secret!  '\nGO\nSELECT 'Sup3r''Secret! '\nGO\n")
    out = server_detail(_FakeError("Incorrect syntax near '  Sup3r'Secret!  '."), b[0])
    check(out == "Incorrect syntax near '***'.",
          "a padded literal echoed with its apostrophe undoubled is masked whole  <-- pinned defect")
    out = server_detail(_FakeError("Incorrect syntax near 'Sup3r'Secret! '."), b[1])
    check("Secret" not in out and "'***'" in out,
          "a literal with only trailing padding is masked whole  <-- pinned defect")
    out = server_detail(_FakeError("Incorrect syntax near ' Sup3r''Secret! '."), b[0])
    check("Secret" not in out, "a padded literal echoed with its apostrophe doubled is masked")
    b, p = split_script("SELECT CAST(N'pa''ss1' AS int)\nGO\n")
    out = server_detail(_FakeError("Conversion failed when converting the nvarchar value "
                                   "'pa'ss1' to data type int."), b[0])
    check("ss1" not in out and "pa" not in out and "'***'" in out,
          "a literal echoed with its apostrophe undoubled is masked whole  <-- pinned defect")
    bs = chr(92)
    b, p = split_script("ALTER LOGIN a WITH PASSWORD = 'it''s" + bs + "Q9' BAD\nGO\n")
    out = server_detail(_FakeError("42000", "[42000] Incorrect syntax near 'it's" + bs + "Q9'. (102)"), b[0])
    check("Q9" not in out and "'***'" in out,
          "a driver error (sqlstate, message) is masked from the message, not its tuple repr  <-- pinned defect")
    out = server_detail(_FakeError("42000", "Incorrect syntax near 'it's'. Cannot open \"db\""),
                        split_script("SELECT 'it''s'\nGO\n")[0][0])
    check("it" not in out.replace("Incorrect", "").replace("syntax", "").replace("Cannot", "")
          and "'***'" in out,
          "an apostrophe literal beside a double quote in a driver message is masked  <-- pinned defect")
    out = server_detail(_FakeError(1, 2), b[0])
    check(out == "(1, 2)", "an error whose second argument is not text falls back to str()")
    out = server_detail(_FakeError("Incorrect syntax near 0x0200A1B2C3D4E5F6."), b[0])
    check("0x0200" not in out and MASK in out, "a hex token in a server message is masked")
    b, p = split_script("CREATE CERTIFICATE c FROM BINARY = 0x3082010A0282010100\nGO\n")
    out = server_detail(_FakeError("Incorrect syntax near '0x3082010A0282010100'."), b[0])
    check(b[0].quoted and "0x3082" not in out,
          "a batch with only a hex literal is quoted, so a server echo of it is masked  <-- pinned defect")

    # ---- decoding
    check(decode_sql(b"SELECT 1") == "SELECT 1", "plain UTF-8 decodes")
    check(decode_sql(b"\xef\xbb\xbfSELECT 1") == "SELECT 1", "a UTF-8 BOM is dropped")
    check(decode_sql("SELECT 1".encode("utf-16")) == "SELECT 1", "UTF-16 LE with a BOM decodes")
    check(decode_sql(b"\xfe\xff" + "SELECT 1".encode("utf-16-be")) == "SELECT 1",
          "UTF-16 BE with a BOM decodes")
    raises(lambda: decode_sql(b"\xff\xfe\x00"), "a truncated UTF-16 file raises")
    raises(lambda: decode_sql(b"SELECT \x80"), "bytes that are not UTF-8 raise")
    raises(lambda: decode_sql("SELECT 1".encode("utf-16-le")),
           "UTF-16 without a BOM is REFUSED: it decodes to NULs  <-- pinned defect")
    raises(lambda: decode_sql(b"SELECT 1\x00; DROP TABLE t"), "a NUL character is REFUSED")
    raises(lambda: decode_sql(b"\xff\xfe\x00\x00" + "SELECT 1".encode("utf-32-le")),
           "UTF-32 is REFUSED")

    # ---- connection string
    s = build_conn_string("HOST\\INST,1433", "db1", DEFAULT_ODBC_DRIVER, False)
    check(s == "DRIVER={ODBC Driver 18 for SQL Server};SERVER=HOST\\INST,1433;"
               "DATABASE=db1;Trusted_Connection=yes;Encrypt=yes;",
          "the connection string is Windows auth with Encrypt=yes spelled out")
    check("TrustServerCertificate" not in s, "certificate trust is off by default")
    check(build_conn_string("h", "d", "x", True).endswith("TrustServerCertificate=yes;"),
          "--trust-server-certificate adds the keyword")
    check("PWD" not in s.upper() and "UID" not in s.upper(),
          "the connection string carries no user or password keyword")
    raises(lambda: build_conn_string("h;Trusted_Connection=no", "d", "x", False),
           "a semicolon in the server name is REFUSED  <-- pinned defect")
    raises(lambda: build_conn_string("h", "d}", "x", False), "a brace in a value is REFUSED")
    raises(lambda: build_conn_string("h", "d\nx", "x", False), "a newline in a value is REFUSED")
    raises(lambda: build_conn_string("", "d", "x", False), "an empty server is REFUSED")
    raises(lambda: build_conn_string("h", "d", "x};UID=sa;PWD=x;DRIVER={x", False),
           "a brace and a semicolon in the ODBC driver name are REFUSED  <-- pinned defect")
    raises(lambda: build_conn_string("h", "d", "", False), "an empty ODBC driver is REFUSED")
    raises(lambda: build_conn_string("h", "", "x", False), "an empty database is REFUSED")

    # ---- parse_check and run_batches against the fake cursor
    script = "CREATE TABLE a (x int)\nGO\nINSERT a VALUES (1)\nGO 2\n-- note\nGO\n"
    batches, problems = split_script(script)
    log = []
    res = parse_check(_FakeCursor(log), _FakeError, batches)
    check(len(res) == 3, "parse_check returns one result per batch")
    check([r[1] for r in res] == ["clean", "clean", "skipped"],
          "a comment-only batch is skipped, the others parse clean")
    check(log[0] == ("flag", "on") and log[-1] == ("flag", "off"),
          "PARSEONLY goes on before the first batch and off after the last")
    check(len(kinds(log, "parse")) == 2 and not kinds(log, "exec"),
          "the check sent each batch once, as parse only, and executed none")
    check("\n".join(format_check(res)).count("parses clean") == 2,
          "the check report has a clean line per statement batch")
    check("x2" in "\n".join(format_check(res)), "a GO count shows as x2 in the report")
    check("x2" in "\n".join(format_split(batches)), "a GO count shows as x2 in the split listing")

    bad, _ = split_script("SELECT 1\nGO\nBADSYNTAX here\nGO\nSELECT 3\nGO\n")
    log = []
    res = parse_check(_FakeCursor(log), _FakeError, bad)
    check([r[1] for r in res] == ["clean", "error", "clean"],
          "one bad batch is reported and the rest are still checked")
    check("Incorrect syntax" in res[1][2], "the server message is kept")
    check(log[-1] == ("flag", "off"), "PARSEONLY is switched off after a failing batch")
    text = "\n".join(format_check(res))
    check("batch 2 (lines 3-3): PARSE ERROR: BADSYNTAX here" in text,
          "the report names the failing batch, its lines and its first statement")
    check("\n      Incorrect syntax near" in text,
          "the server message sits on its own line, indented six spaces")
    res = parse_check(_FakeCursor([]), _FakeError,
                      split_script("SELECT 1\nGO\nLONGERR\nGO\n")[0])
    check(len(res[1][2]) == DETAIL_WIDTH == 300, "a long server message is cut to 300 characters")
    res = parse_check(_FakeCursor([]), _FakeError,
                      split_script("ALTER LOGIN a WITH PASSWORD = 'Hunter2' LITERALERR\nGO\n")[0])
    check(res[0][2] == "Incorrect syntax near '***'." and "Sup3r" not in "\n".join(format_check(res)),
          "a literal the server repeats in its message is masked  <-- pinned defect")
    res = parse_check(_FakeCursor([]), _FakeError,
                      split_script("SELECT 1 LITERALERR\nGO\n")[0])
    check("Sup3rS3cret" in res[0][2],
          "a batch with no literal keeps the server message as it is")

    log = []
    raises_in = []
    try:
        parse_check(_FakeCursor(log), _FakeError,
                    split_script("SELECT 1\nGO\nBOOMPARSE\nGO\n")[0])
    except RuntimeError:
        raises_in.append(1)
    check(raises_in and log[-1] == ("flag", "off"),
          "PARSEONLY is switched off even when a batch raises a non-driver error")

    log = []
    raises_in = []
    try:
        parse_check(_FakeCursor(log, fail_on=True), _FakeError, batches)
    except _FakeError:
        raises_in.append(1)
    check(raises_in and not kinds(log, "parse"),
          "if SET PARSEONLY ON fails no batch is sent  <-- pinned defect")
    raises_in = []
    try:
        parse_check(_FakeCursor([], fail_off=True), _FakeError, batches)
    except _FakeError:
        raises_in.append(1)
    check(raises_in, "if SET PARSEONLY OFF fails the error is not swallowed")

    log = []
    n, fail = run_batches(_FakeCursor(log), _FakeError, batches)
    check(n == 2 and fail is None, "run_batches executes every statement batch")
    check(len(kinds(log, "exec")) == 3, "GO 2 executes the batch twice")
    log = []
    n, fail = run_batches(_FakeCursor(log), _FakeError,
                          split_script("SELECT 1\nGO\nRUNFAIL\nGO 3\nSELECT 3\nGO\n")[0])
    check(n == 1 and fail[0].index == 2 and fail[1] == 1,
          "run_batches stops at the first run-time failure")
    check(len(kinds(log, "exec")) == 2, "nothing after the failing batch ran")
    n, fail = run_batches(_FakeCursor([]), _FakeError,
                          split_script("SELECT 1\nGO\nFAILRUN2\nGO 3\n")[0])
    check(n == 1 and fail[0].index == 2 and fail[1] == 2,
          "run_batches reports the run number that failed  <-- pinned defect")
    n, fail = run_batches(_FakeCursor([]), _FakeError,
                          split_script("SELECT 1\nGO\nNEXTFAIL\nGO\n")[0])
    check(fail is not None and fail[0].index == 2,
          "an error raised from a later result set is caught  <-- pinned defect")
    n, fail = run_batches(_FakeCursor([]), _FakeError,
                          split_script("MULTI\nGO\n")[0])
    check(n == 1 and fail is None, "a batch with extra result sets drains them")

    # ---- end to end through main(), real files in a temp directory
    tmp = tempfile.mkdtemp(prefix="sqldeploy-test-")
    try:
        def write(name, data):
            path = os.path.join(tmp, name)
            with open(path, "wb") as handle:
                handle.write(data)
            return path

        good = write("good.sql", b"\xef\xbb\xbfCREATE TABLE a (x int)\nGO\nINSERT a VALUES (1)\nGO\n")
        broken = write("broken.sql", b"CREATE TABLE a (x int)\nGO\nBADSYNTAX\nGO\nDROP TABLE a\nGO\n")
        runfail = write("runfail.sql", b"SELECT 1\nGO\nRUNFAIL\nGO\nSELECT 3\nGO\n")
        junk = write("junk.sql", b"SELECT 1\nGO;\n")
        blank = write("blank.sql", b"-- nothing here\nGO\n")
        binary = write("binary.sql", b"SELECT \x80\n")
        server = ["--server", "HOST", "--database", "db1"]
        header = write("header.sql", b"-- header note\nGO\nSELECT 1\nGO\n")
        run2 = write("run2.sql", b"SELECT 1\nGO\nFAILRUN2 x\nGO 3\n")
        tran_fail = write("tran_fail.sql", b"BEGIN TRANSACTION\nGO\nCREATE TABLE a (x int)\nGO\nRUNFAIL\nGO\n")
        tran_boom = write("tran_boom.sql", b"BEGIN TRANSACTION\nGO\nBOOMRUN\nGO\n")
        tran_late = write("tran_late.sql", b"SELECT 1\nGO\nRUNFAIL\nGO\nBEGIN TRAN\nGO\n")
        open_tran = write("open_tran.sql", b"BEGIN TRANSACTION\nGO\nCREATE TABLE a (x int)\nGO\n")
        shut_tran = write("shut_tran.sql", b"BEGIN TRANSACTION\nGO\nCREATE TABLE a (x int)\nGO\nCOMMIT\nGO\n")
        dupkey = write("dupkey.sql", b"INSERT dbo.cfg (k) VALUES ('Sup3rS3cret!x') -- DUPKEY\nGO\n")
        dupkey_nolit = write("dupkey_nolit.sql", b"INSERT dbo.cfg (k) SELECT k FROM dbo.staging -- DUPKEY\nGO\n")
        ctrlc = write("ctrlc.sql", b"SELECT 1\nGO\nCTRLC\nGO\nSELECT 3\nGO\n")
        accent = write("caf\u00e9.sql", b"SELECT 1\nGO\n")

        # ---- the argument parser
        ok = _parser().parse_args([good, "--split-only"])
        check(ok.path == good and ok.split_only and not ok.apply,
              "a path and --split-only parse")
        refused = []
        for argv in ([good, "--split-only", "--dry-run"],
                     [good, "--split-only", "extra.sql"],
                     [good, "--split-only", "--apply=1"],
                     [good, "--split"],
                     [good, "--serv", "h", "--database", "d"]):
            code, out, err = run(argv, _fake_connect([], []))
            refused.append((code, out, err.startswith("error:") and "cannot read" not in err))
        check(all(c == EXIT_USAGE and o == "" and e for c, o, e in refused),
              "an unknown flag, a second path, --apply=1 and abbreviated flags are REFUSED")
        log, conns = [], []
        for flag in ("--app", "--appl", "--ap", "--a"):
            code, out, err = run([good, "--server", "h", "--database", "d", flag],
                                 _fake_connect(log, conns))
            check(code == EXIT_USAGE and not conns and not log and "cannot read" not in err,
                  "a prefix %s of --apply is REFUSED before any connection  <-- pinned defect" % flag)
        code, out, err = run([good, "--server", "h", "--database", "d", "--dry-run"],
                             _fake_connect(log, conns))
        check(code == EXIT_USAGE and not conns and "cannot read" not in err,
              "--dry-run is REFUSED, not ignored  <-- pinned defect")
        check(_parser().allow_abbrev is False, "the parser sets allow_abbrev=False")
        check((EXIT_OK, EXIT_REFUSED, EXIT_APPLY_FAILED, EXIT_CONNECT, EXIT_USAGE)
              == (0, 1, 2, 3, 64), "the exit codes are 0, 1, 2, 3 and 64 as the README says")
        for argv in ([good, "--split-only", "--password", "hunter2"],
                     [good, "--split-only", "--password=hunter2"],
                     ["--password", "hunter2", good, "--split-only"]):
            code, out, err = run(argv)
            check(code == EXIT_USAGE and "--password" in err and "hunter2" not in err + out,
                  "an unknown flag is named but its value is not echoed  <-- pinned defect")
        code, out, err = run([good, "--split-only", "--apply=hunter2"])
        check(code == EXIT_USAGE and "takes no value" in err and "hunter2" not in err,
              "a value given to --apply is refused without echoing it  <-- pinned defect")
        code, out, err = run([good, "--split-only", "--server"])
        check(code == EXIT_USAGE and "expected one argument" in err,
              "a flag that needs a value and has none is a usage error")
        code, out, err = run([good, "--split-only", "--caf\u00e9", "--" + "a" * 50])
        check(code == EXIT_USAGE and "2 more not shown" in err
              and all(32 <= ord(ch) < 127 for ch in err.strip()),
              "a flag with odd characters or a long name is counted, not echoed")
        sel_refused = False
        try:
            _parser().parse_args(["--sel"])
        except UsageError:
            sel_refused = True
        check(sel_refused, "--sel is not accepted as --self-test  <-- pinned defect")

        # ---- usage rules in main()
        code, out, err = run([])
        check(code == EXIT_USAGE and "path" in err, "no path and no --self-test is a usage error")
        code, out, err = run([good])
        check(code == EXIT_USAGE and "--server" in err and "cannot read" not in err,
              "no --server and no --split-only is a usage error")
        code, out, err = run([good, "--server", "h"])
        check(code == EXIT_USAGE and "--database" in err and "cannot read" not in err,
              "--server without --database is a usage error")
        code, out, err = run([good, "--split-only", "--apply"])
        check(code == EXIT_USAGE and "--apply" in err and "cannot read" not in err,
              "--split-only with --apply is a usage error")
        code, out, err = run([good, "--split-only", "--server", "h"])
        check(code == EXIT_USAGE and "--server" in err and "cannot read" not in err,
              "--split-only with --server is a usage error")
        code, out, err = run([good, "--split-only", "--expect-server", "h"])
        check(code == EXIT_USAGE and "--expect-server" in err,
              "--split-only with --expect-server is a usage error")

        # ---- which server answered
        def reach(targets, *flags):
            log = []
            code, out, err = run([good, "--server", "alias1", "--database", "appdb"]
                                 + list(flags), _fake_connect(log, [], targets=targets))
            return code, out, err, log

        code, out, err, log = reach([("SRV-B", "appdb")], "--expect-server", "srv-a",
                                    "--apply")
        check(code == EXIT_CONNECT and "reached SRV-B" in err and not log,
              "--apply through an alias that reaches another server sends no batch  "
              "<-- pinned defect")
        code, out, err, log = reach([("SRV-A", "appdb"), ("SRV-B", "appdb")],
                                    "--expect-server", "srv-a", "--apply")
        check(code == EXIT_CONNECT and "no batch was run" in err
              and kinds(log, "parse") and not kinds(log, "exec"),
              "an alias that moves between the check and the run stops the run  "
              "<-- pinned defect")
        code, out, err, log = reach([("SRV-A", "master")], "--apply")
        check(code == EXIT_CONNECT and "reached master" in err and not log,
              "a connection that landed in another database is refused, with no flag")
        code, out, err, log = reach([(None, "appdb")], "--expect-server", "srv-a")
        check(code == EXIT_CONNECT and not log,
              "a server that gives no name does not match --expect-server")
        code, out, err, log = reach([("SRV-A", "AppDb")], "--expect-server", "srv-a",
                                    "--apply")
        check(code == EXIT_OK and kinds(log, "exec")
              and "connected to server SRV-A, database AppDb" in out,
              "the expected server in another case is accepted and named in the output")
        code, out, err, log = reach([("SRV-B", "appdb")])
        check(code == EXIT_OK and "connected to server SRV-B" in out,
              "without --expect-server the check still names the server it reached")

        code, out, err = run([good, "--server", "h;x", "--database", "d"])
        check(code == EXIT_USAGE and "semicolon" in err and "cannot read" not in err,
              "a bad connection value is a usage error")
        code, out, err = run(["-h"])
        check(code == EXIT_OK and "--apply" in out, "--help prints the flags and exits 0")
        code, out, err = run(["--help"])
        check(code == EXIT_OK and "--apply" in out, "--help alone prints the flags and exits 0")
        for argv in ([good, "-h", "myhost", "--database", "d", "--apply"],
                     ["-hFOO"], ["--help", "--apply"], [good, "--split-only", "-h"]):
            log, conns = [], []
            code, out, err = run(argv, _fake_connect(log, conns))
            check(code == EXIT_USAGE and not conns and not log and "usage:" not in out,
                  "-h next to other arguments is a usage error, never exit 0  <-- pinned defect")

        code, out, err = run([good, "--split-only"])
        check(code == EXIT_OK and "2 batch(es)" in out and "SPLIT ONLY" in out,
              "--split-only lists the batches and exits 0")
        code, out, err = run([accent, "--split-only"])
        check(code == EXIT_OK and "caf?.sql: 1 batch(es)" in out,
              "a non-ASCII character in the script path is printed as ?  <-- pinned defect")
        code, out, err = run([header, "--split-only"])
        check(code == 0 and "2 batch(es), 1 with statements" in out,
              "--split-only exits 0 for a script with a comment-only first batch")

        log, conns = [], []
        code, out, err = run([good] + server, _fake_connect(log, conns))
        check(code == EXIT_OK and "CHECK MODE" in out and "nothing was written" in out,
              "the default run is a check and says nothing was written")
        check(not kinds(log, "exec"), "the default run executes no batch  <-- pinned defect")
        check(conns[1].closed, "the connection is closed after a check")
        check(conns[0].startswith("DRIVER={ODBC Driver 18 for SQL Server};SERVER=HOST;"),
              "main() connects with the built connection string")

        log, conns = [], []
        code, out, err = run([header] + server, _fake_connect(log, conns))
        check(code == 0 and "skipped, nothing to run" in out and "failed to parse" not in out,
              "a check of a script with a comment-only batch exits 0  <-- pinned defect")
        log, conns = [], []
        code, out, err = run([header] + server + ["--apply"], _fake_connect(log, conns))
        check(code == 0 and "DEPLOY OK - 1 batch(es)" in out and len(kinds(log, "exec")) == 1,
              "--apply runs a script with a comment-only batch  <-- pinned defect")
        log, conns = [], []
        code, out, err = run([broken] + server, _fake_connect(log, conns))
        check(code == 1 and "1 batch(es) failed to parse" in out,
              "a check with a bad batch exits 1")
        log, conns = [], []
        code, out, err = run([broken] + server + ["--apply"], _fake_connect(log, conns))
        check(code == EXIT_REFUSED and not kinds(log, "exec"),
              "--apply with one unparseable batch runs NOTHING  <-- pinned defect")

        dyn = write("dyn.sql", b"SELECT 1\nGO\nEXEC('SELEC 1')\nGO\n")
        for extra, label in (([], "a check"), (["--apply"], "--apply")):
            log, conns = [], []
            code, out, err = run([dyn] + server + extra, _fake_connect(log, conns))
            check(code == EXIT_REFUSED and not log and not conns
                  and "batch 2 (lines 3-3): REFUSED" in out and "--allow-dynamic" in out,
                  "%s of a script with EXEC text is REFUSED before any connection  <-- pinned defect"
                  % label)
        log, conns = [], []
        code, out, err = run([dyn] + server + ["--allow-dynamic"], _fake_connect(log, conns))
        check(code == EXIT_OK and "batch 2 (lines 3-3): parses clean (dynamic SQL text not parsed)" in out
              and "batch 1 (lines 1-1): parses clean, " in out and "CHECK MODE" in out,
              "--allow-dynamic checks, and the verdict says the EXEC text was not parsed  <-- pinned defect")
        log, conns = [], []
        code, out, err = run([dyn] + server + ["--allow-dynamic", "--apply"], _fake_connect(log, conns))
        check(code == EXIT_OK and "DEPLOY OK - 2 batch(es)" in out and len(kinds(log, "exec")) == 2,
              "--allow-dynamic with --apply runs the batches")
        code, out, err = run([dyn, "--split-only"])
        check(code == EXIT_OK and "batch 2 (lines 3-3): 16 chars [dynamic SQL]: EXEC('***')" in out
              and "batch 1 (lines 1-1): 9 chars: SELECT 1" in out,
              "--split-only lists the EXEC batch and marks it, and does not refuse")
        noexec = write("dynnoexec.sql", b"EXEC('SET NOEXEC ON')\nGO\nSELECT 1\nGO\n")
        code, out, err = run([noexec, "--split-only"])
        check(code == EXIT_REFUSED and "sets NOEXEC" in out,
              "SET NOEXEC inside an EXEC string is REFUSED, even with --split-only  <-- pinned defect")

        log, conns = [], []
        code, out, err = run([good] + server + ["--apply"], _fake_connect(log, conns))
        check(code == EXIT_OK and "DEPLOY OK - 2 batch(es)" in out and len(kinds(log, "exec")) == 2,
              "--apply on a clean script runs every batch")
        flags = [i[1] for i in log if i[0] == "flag"]
        first_exec = [i for i, item in enumerate(log) if item[0] == "exec"][0]
        check(flags == ["on", "off"] and log.index(("flag", "off")) < first_exec,
              "--apply parses everything and turns PARSEONLY off before the first real run")
        check(conns[1].closed, "the connection is closed after --apply")

        log, conns = [], []
        code, out, err = run([runfail] + server + ["--apply"], _fake_connect(log, conns))
        check(code == EXIT_APPLY_FAILED and "already ran and are committed" in out,
              "a run-time failure under --apply exits 2 and says what is committed")
        check(len(kinds(log, "exec")) == 2, "--apply stops at the failing batch")
        check(code == 2, "a run-time failure under --apply exits with the number 2")
        check("1 earlier batch(es) already ran" in out and "Runs 1 to" not in out
              and "contain BEGIN TRANSACTION" not in out,
              "a failure on run 1 prints neither a run count nor a transaction note")

        log, conns = [], []
        code, out, err = run([run2] + server + ["--apply"], _fake_connect(log, conns))
        check(code == EXIT_APPLY_FAILED and "batch 2 (lines 3-3) FAILED on run 2:" in out
              and "1 earlier batch(es) already ran" in out
              and "Runs 1 to 1 of this batch also ran and are committed." in out
              and "may also have changed data" in out,
              "a GO N batch that fails on run 2 says run 1 is committed  <-- pinned defect")

        log, conns = [], []
        code, out, err = run([tran_fail] + server + ["--apply"], _fake_connect(log, conns))
        check(code == EXIT_APPLY_FAILED and "batch(es) 1 contain BEGIN TRANSACTION" in out
              and "may be too high" in out,
              "a failure in a script with BEGIN TRANSACTION does not promise a commit  <-- pinned defect")
        code, out, err = run([tran_boom] + server + ["--apply"], _fake_connect([], []))
        check(code == EXIT_APPLY_FAILED and "unexpected error" in out
              and "batch(es) 1 contain BEGIN TRANSACTION" in out,
              "an unexpected error in a script with BEGIN TRANSACTION carries the same note")
        code, out, err = run([tran_late] + server + ["--apply"], _fake_connect([], []))
        check(code == EXIT_APPLY_FAILED and "contain BEGIN TRANSACTION" not in out,
              "a BEGIN TRANSACTION in a batch after the failure is not mentioned")

        log, conns = [], []
        code, out, err = run([open_tran] + server + ["--apply"], _fake_connect(log, conns))
        check(code == EXIT_APPLY_FAILED and "DEPLOY INCOMPLETE" in out and "DEPLOY OK" not in out
              and "1 transaction(s) were still open" in out and conns[1].closed,
              "a script that opens a transaction and never commits is not reported OK  <-- pinned defect")
        code, out, err = run([shut_tran] + server + ["--apply"], _fake_connect([], []))
        check(code == EXIT_OK and "DEPLOY OK - 3 batch(es)" in out,
              "a script that commits what it opens is reported OK")
        code, out, err = run([good] + server + ["--apply"], _fake_connect([], [], fail_count=True))
        check(code == EXIT_APPLY_FAILED and "unexpected error" in out and "count failed" in out
              and "DEPLOY OK" not in out,
              "if the open transaction count cannot be read the deploy is not reported OK  <-- pinned defect")
        log, conns = [], []
        code, out, err = run([dupkey] + server + ["--apply"], _fake_connect(log, conns))
        check(code == EXIT_APPLY_FAILED and "Sup3rS3cret" not in out
              and "The duplicate key value is (***). (2627)" in out,
              "a duplicate key value the server prints in parentheses is masked  <-- pinned defect")
        log, conns = [], []
        code, out, err = run([dupkey_nolit] + server + ["--apply"], _fake_connect(log, conns))
        check(code == EXIT_APPLY_FAILED and "Sup3rS3cret" not in out
              and "The duplicate key value is (***). (2627)" in out,
              "a duplicate key value is masked when the batch has no literal  <-- pinned defect")

        log, conns = [], []
        code, out, err = run([ctrlc] + server + ["--apply"], _fake_connect(log, conns))
        check(code == EXIT_APPLY_FAILED and "unexpected error" in out and "KeyboardInterrupt" in out
              and conns[1].closed and len(kinds(log, "exec")) == 2,
              "Ctrl+C during --apply is caught, says some batches ran and closes  <-- pinned defect")

        log, conns = [], []
        code, out, err = run([good] + server + ["--apply"],
                             _fake_connect(log, conns, fail_close=True))
        check(code == EXIT_OK and "DEPLOY OK - 2 batch(es)" in out
              and "warning: closing the connection failed: close failed" in err,
              "a close error after --apply still prints the verdict  <-- pinned defect")
        code, out, err = run([good] + server, _fake_connect([], [], fail_close=True))
        check(code == EXIT_OK and "CHECK MODE" in out and "closing the connection failed" in err,
              "a close error after a check still prints the verdict")

        code, out, err = run([junk] + server, _fake_connect([], conns))
        check(code == EXIT_REFUSED and "REFUSED" in out and "nothing was sent" in out,
              "a script with a split problem exits 1 before connecting")
        utf16 = write("utf16.sql", "SELECT 1\nGO\nSELECT 2\nGO\n".encode("utf-16"))
        code, out, err = run([utf16, "--split-only"])
        check(code == EXIT_OK and "2 batch(es), 2 with statements" in out,
              "a UTF-16 script with a BOM splits end to end through main()")
        code, out, err = run([blank, "--split-only"])
        check(code == EXIT_REFUSED and "no statements" in out, "a script with no statements exits 1")
        code, out, err = run([binary, "--split-only"])
        check(code == EXIT_USAGE and "cannot read" in err, "a file that is not text exits 64")
        code, out, err = run([os.path.join(tmp, "missing.sql"), "--split-only"])
        check(code == EXIT_USAGE and "cannot read" in err, "a missing file exits 64")
        legacy = write("legacy.sql", b"SELECT '\xe9'\nGO\n")
        code, out, err = run([legacy, "--split-only"])
        check(code == EXIT_USAGE and "save the file as UTF-8" in err,
              "a legacy-encoded script exits 64 and says to save it as UTF-8")
        check("save the file as UTF-8" not in run([os.path.join(tmp, "missing.sql"), "--split-only"])[2],
              "a missing file gets no encoding hint")

        code, out, err = run([good] + server, _fake_connect([], [], fail_connect=True))
        check(code == EXIT_CONNECT and "no batch was run" in err,
              "a failed connection exits 3")
        log, conns = [], []
        code, out, err = run([good] + server + ["--apply"],
                             _fake_connect(log, conns, fail_on=True))
        check(code == EXIT_CONNECT and not log[1:] and not kinds(log, "exec"),
              "if parse-only mode cannot start, --apply exits 3 and runs nothing  <-- pinned defect")
        check(conns[1].closed, "the connection is closed after a parse-only failure")
        log, conns = [], []
        code, out, err = run([good] + server + ["--apply"],
                             _fake_connect(log, conns, fail_off=True))
        check(code == EXIT_CONNECT and not kinds(log, "exec"),
              "if PARSEONLY cannot be switched off, --apply runs nothing")

        class _DeadOnApply(object):
            """Parse check passes, then the second connection is refused."""
            def __init__(self):
                self.calls = 0

            def __call__(self, conn_string):
                self.calls += 1
                if self.calls == 2:
                    raise _FakeError("server went away")
                return _FakeConn([], targets=[("HOST", "db1")]), _FakeError

        code, out, err = run([good] + server + ["--apply"], _DeadOnApply())
        check(code == EXIT_CONNECT and "no batch was run: server went away" in err,
              "a connection lost between the check and the run exits 3")

        # the real default connector, with a fake pyodbc module
        class _FakePyodbc(object):
            Error = _FakeError

            def __init__(self):
                self.seen = []

            def connect(self, conn_string, autocommit=False):
                self.seen.append((conn_string, autocommit))
                return _FakeConn([])

        fake = _FakePyodbc()
        saved = sys.modules.pop("pyodbc", None)
        try:
            sys.modules["pyodbc"] = fake
            conn, err_cls = _connect_pyodbc("DRIVER={x};")
            check(fake.seen == [("DRIVER={x};", True)] and err_cls is _FakeError,
                  "the default connector passes autocommit=True and returns the driver Error class")
            sys.modules["pyodbc"] = None
            code, out, err = run([good] + server)
            check(code == EXIT_CONNECT and "pyodbc is not installed" in err,
                  "a missing pyodbc exits 3 with an install hint")
        finally:
            sys.modules.pop("pyodbc", None)
            sys.modules.update({"pyodbc": saved} if saved else {})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ---- a module changed on the server
    old_p = "CREATE PROCEDURE dbo.p AS\r\nSELECT 1\r\n"
    new_p = "CREATE OR ALTER PROCEDURE dbo.p AS\nSELECT 2\n"
    key = "[dbo].[p]"
    tmp3 = tempfile.mkdtemp(prefix="sqldeploy-test-")
    try:
        def put(name, body):
            path = os.path.join(tmp3, name)
            with open(path, "wb") as handle:
                handle.write(body.encode("utf-8"))
            return path

        old_path = put("old.sql", "SELECT 0\nGO\n" + old_p + "GO\n")
        new_path = put("new.sql", "SELECT 0\nGO\n" + new_p + "GO\n")

        def deploy(modules, *extra, **kw):
            log = []
            code, out, err = run(
                [kw.get("path", new_path), "--server", "h", "--database", "d"]
                + (["--last-deployed", kw.get("old", old_path)]
                   if kw.get("check", True) else []) + list(extra),
                _fake_connect(log, [], modules=modules))
            return code, out, err, len(kinds(log, "exec"))

        fixed = {key: "CREATE PROCEDURE dbo.p AS\r\nSELECT 1 -- hotfix\r\n"}
        code, out, err, ran = deploy([fixed], "--apply")
        check(code == EXIT_REFUSED and ran == 0
              and "CHANGED ON THE SERVER: [dbo].[p]: its text on the server is "
                  "not the last deployed text" in out,
              "--apply over a procedure changed on the server runs NOTHING  <-- pinned defect")
        check(deploy([fixed])[0] == EXIT_REFUSED,
              "the preview refuses the same procedure  <-- pinned defect")
        code, out, err, ran = deploy([fixed], "--apply", check=False)
        check(code == EXIT_OK and ran == 2 and "CHANGED" not in out,
              "without --last-deployed the procedure is overwritten, as before")
        code, out, err, ran = deploy([{key: old_p}], "--apply")
        check(code == EXIT_OK and ran == 2 and "1 object(s) checked" in out,
              "a server that still holds the last deployed text is deployed to")
        check(deploy([{key: "CREATE   PROCEDURE dbo.p AS\nSELECT 2"}], "--apply")[0]
              == EXIT_OK, "a server that already holds the new text is deployed to")
        check(deploy([{}], "--apply")[0] == EXIT_OK,
              "a procedure the server does not have is created")
        code, out, err, ran = deploy([{key: old_p}, fixed], "--apply")
        check(code == EXIT_REFUSED and ran == 0 and "CHANGED ON THE SERVER" in out,
              "a change made between the preview and the run is REFUSED  <-- pinned defect")
        code, out, err, ran = deploy([{key: None}], "--apply")
        check(code == EXIT_REFUSED and "does not show its text" in out,
              "a procedure whose text is hidden is REFUSED, not taken as unchanged"
              "  <-- pinned defect")
        code, out, err, ran = deploy([{key: "CREATE /* c */ PROCEDURE dbo.p AS SELECT 1"}])
        check(code == EXIT_REFUSED and "is not the last deployed text" in out,
              "a server text whose header cannot be read is REFUSED")
        code, out, err, ran = deploy([fixed], old=put("none.sql", "SELECT 1\n"))
        check(code == EXIT_REFUSED and "not in the last deployed script" in out,
              "a procedure missing from the last deployed script is REFUSED"
              "  <-- pinned defect")
        for text, why in (
                ("CREATE TRIGGER t ON DATABASE FOR DROP_TABLE AS SELECT 1", "looked up by name"),
                ("ALTER TRIGGER t ON ALL SERVER FOR LOGON AS SELECT 1", "looked up by name"),
                ("CREATE /* c */ VIEW v AS SELECT 1 a", "header cannot be read")):
            bad = put("bad.sql", text + "\n")
            code, out, err, ran = deploy([{}], path=bad)
            check(code == EXIT_REFUSED and why in out and "batch 1 (lines 1-1)" in out,
                  "a module that cannot be looked up is REFUSED: %s" % text[:24])
            check(deploy([{}], old=bad)[0] == EXIT_USAGE,
                  "and it is a usage error in the last deployed script")
        check(deploy([{}], old=put("go.sql", "SELECT 1 GO\n"))[0] == EXIT_USAGE
              and deploy([{}], old=os.path.join(tmp3, "absent.sql"))[0] == EXIT_USAGE,
              "a last deployed script that cannot be split or read exits 64")
        code, out, err = run([new_path, "--split-only", "--last-deployed", ""])
        check(code == EXIT_USAGE and "--last-deployed" in err,
              "--split-only refuses --last-deployed, even an empty one")
    finally:
        shutil.rmtree(tmp3, ignore_errors=True)

    same = module_of(old_p)
    check(same[0] == key and all(module_of(t) == (key, same[1]) for t in (
        "\n\nALTER PROC [dbo] . [p] AS\nSELECT 1", 'create or\nalter procedure "dbo"."p" AS  \nSELECT 1')),
        "the verb, the name's quoting, line endings and line-end spaces do not count as a change")
    check(module_of("CREATE PROC DBO.P AS\nSELECT 1")[1] == same[1],
          "the letter case of the name does not count as a change")
    check(module_of("CREATE PROCEDURE dbo.p AS\nselect 1")[1] != same[1]
          and module_of("-- note\n" + old_p)[1] != same[1]
          and module_of("CREATE VIEW dbo.p AS\nSELECT 1")[1] != same[1],
          "a change of letter case, a comment or the kind of object is a change")
    check(module_of("CREATE TABLE dbo.p (a int)") is None
          and module_of("-- CREATE VIEW v AS SELECT 1\nSELECT 1") is None
          and module_of("SELECT 'x'\nCREATE VIEW v AS SELECT 1") is None,
          "a table, a commented view and a later statement are not modules")
    check(module_of("/* a */ -- b\nCREATE VIEW [a]]b].\"c\"\"d\" AS SELECT 1 x")[0]
          == '[a]]b].[c"d]', "escaped quotes in a name are read")
    raises(lambda: module_of("\n" * 5000 + "CREATE /* c */ VIEW v AS SELECT 1 a"),
           "thousands of blank lines before a refused header do not hang the tool")
    check(module_of("CREATE FUNCTION f() RETURNS int AS BEGIN RETURN 1 END")[0] == "[f]"
          and module_of("CREATE TRIGGER dbo.t ON dbo.x AFTER INSERT AS SELECT 1")[0]
          == "[dbo].[t]", "a function and a table trigger are looked up")

    # ---- an error that is not a driver error
    log, conns = [], []
    tmp2 = tempfile.mkdtemp(prefix="sqldeploy-test-")
    try:
        boom_path = os.path.join(tmp2, "boom.sql")
        with open(boom_path, "wb") as handle:
            handle.write(b"SELECT 1\nGO\nBOOMRUN\nGO\nSELECT 3\nGO\n")
        code, out, err = run([boom_path, "--server", "h", "--database", "d",
                              "--apply"], _fake_connect(log, conns))
        check(code == EXIT_APPLY_FAILED and "unexpected error" in out
              and "may already have run" in out and conns[1].closed,
              "an unexpected error during --apply exits 2 and does not claim nothing ran")
        check(len(kinds(log, "exec")) == 2, "--apply stopped at the unexpected error")
        with open(boom_path, "wb") as handle:
            handle.write(b"SELECT 1\nGO\nBOOMPARSE\nGO\n")
        code, out, err = run([boom_path, "--server", "h", "--database", "d"],
                             _fake_connect([], []))
        check(code == EXIT_CONNECT and "no batch was run" in err,
              "an unexpected error during a check exits 3")
    finally:
        shutil.rmtree(tmp2, ignore_errors=True)

    # ---- the harness itself can go red
    meta = _Checker()
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink):
        meta.check(True, "a")
        meta.check(False, "b")
        meta.raises(lambda: int("x"), "c")
        meta.raises(lambda: {}["k"], "d")
        meta.raises(lambda: None, "e")
        code = meta.report()
    check(code == 1 and meta.passed == 2 and len(meta.failed) == 3,
          "the harness counts a failing check, a wrong exception and a missing one")
    check("3 failed" in sink.getvalue() and "FAILED: e" in sink.getvalue(),
          "the harness report names every failed label")

    # ---- nothing else may write, and no secret path exists
    with io.open(os.path.abspath(__file__), "rb") as handle:
        source_bytes = handle.read()
    source = source_bytes.decode("ascii")
    check(all(byte < 128 for byte in source_bytes), "the source is pure ASCII")
    check(("envi" + "ron") not in source and ("get" + "env") not in source,
          "no process setting is read, so none can switch on --apply")
    import ast
    tree = ast.parse(source)
    check(not [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)],
          "the source has no f-strings")

    return harness.report()


if __name__ == "__main__":  # pragma: no branch
    sys.exit(main())
