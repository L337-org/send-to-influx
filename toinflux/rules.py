"""A small arithmetic expression language for control rules.

A control decides what to aim for from the estate's own data: hold the conservatory at
the greater of the user's target or dew point plus five, cap the heaters when grid carbon
is high, run only while it is cold outside. Those are expressions, and they arrive from a
configuration file that an MCP client can also write.

So they are **parsed, never evaluated as code**. The grammar is arithmetic over numbers
and nothing else: no strings, no attribute access, no indexing, no assignment, no calls
except a fixed table of five. There is no path from a rule to an object, an import or a
filesystem, because the language has no way to express one.

``simpleeval`` and ``asteval`` were the obvious alternatives and were rejected: both
evaluate a subset of the Python AST, which is a far larger surface to defend than a
numbers-only grammar needs, and both carry their own history of hardening around
operators and resource exhaustion.

Identifiers resolve against a binding table declared by the control, checked when the
rule is parsed rather than when it runs, so an undeclared name is a configuration error
an operator sees at ``--check-config`` rather than a surprise at three in the morning.

Truth is a number: a comparison yields 1.0 or 0.0, ``if`` treats any non-zero value as
true, and a rule used as a gate is true when it evaluates non-zero. Keeping one type
means there is no boolean/number coercion to get wrong - including for ``and``/``or``,
which return 1.0 or 0.0 rather than one of their operands as Python's do.

Precedence runs ``or`` < ``and`` < ``not`` < comparison < ``+ -`` < ``* /`` < unary
minus, which is Python's order, because anyone writing one of these has that order in
their fingers already. ``and``, ``or`` and ``if`` short-circuit, so a rule can guard
its own arithmetic: ``divisor != 0 and total / divisor > 5`` never divides by zero.
(``not`` is unary, so there is nothing for it to skip.)
"""

__author__ = "Gavin Lucas"
__copyright__ = "Copyright (C) 2026 Gavin Lucas"
__license__ = "MIT"

import dataclasses
import math
import re
from dataclasses import dataclass
from typing import Protocol
from toinflux.exceptions import ConfigError, ToInfluxError
from toinflux.general import render_values


class RuleSyntaxError(ConfigError):
    """A rule could not be parsed, or names something that was never declared.

    A ``ConfigError`` because that is what it is: waiting does not fix it, and the
    operator has to edit the control before it can run. Carries the offset into the rule
    text so a caller can say where, not merely that.

    Built through :func:`_syntax_error` rather than a custom ``__init__``, so the
    exception carries exactly one argument and survives ``copy`` and ``pickle`` the way
    every other exception in the project does.

    Attributes:
        offset (int): character position in the rule text the problem was found at, or
            -1 when it was raised without one
    """

    offset = -1


def _syntax_error(message, offset):
    """Build a syntax error that knows where it happened.

    Args:
        message (str): what was wrong, without the rule text or the control's name
        offset (int): character position in the rule text

    Returns:
        RuleSyntaxError: ready to raise
    """
    error = RuleSyntaxError(f"{message} at offset {offset}")
    error.offset = offset
    return error


class RuleEvaluationError(ToInfluxError):
    """A parsed rule could not produce a value this cycle.

    Deliberately not a ``ConfigError``: the rule is well-formed and the configuration is
    fine. Something about *this evaluation* failed - a division by zero once an input hit
    a particular value. The control's fail-safe handles it, which is a different response
    from refusing to start, so it is a different type.
    """


# The whole function table. Adding one is a deliberate widening of what a rule can do and
# belongs in the design record, not in passing.
#
# Each entry is (minimum arguments, maximum arguments or None for unbounded).
FUNCTION_ARITY = {
    "min": (2, None),
    "max": (2, None),
    "abs": (1, 1),
    "clamp": (3, 3),
    "if": (3, 3),
}

# Reserved: these are operators, so a control cannot declare an input called `and` and
# then wonder why its rule will not parse.
KEYWORDS = frozenset({"and", "or", "not"})

COMPARISONS = {
    "<": lambda left, right: left < right,
    "<=": lambda left, right: left <= right,
    ">": lambda left, right: left > right,
    ">=": lambda left, right: left >= right,
    "==": lambda left, right: left == right,
    "!=": lambda left, right: left != right,
}

# Longest first, so "<=" is never read as "<" followed by a stray "=".
#
# Public because the control schema a client is handed describes this language, and a
# second list of operators written out there would be a copy that drifts: a rule the parser
# accepts and the documentation has never heard of is the cheaper half of that failure.
OPERATORS = ("<=", ">=", "==", "!=", "<", ">", "+", "-", "*", "/")

# Bounds on what a rule may be, because a rule is external input: an MCP client writes
# one. Without them a deeply nested expression exhausts the interpreter's stack and
# escapes as RecursionError - not a RuleSyntaxError, so it crashes the caller rather
# than being reported as the bad rule it is.
#
# Both are far beyond any real rule: the worked example in the design note nests three
# levels and runs to forty characters.
#
# The depth figure is measured rather than picked. Recursive descent costs about ten
# Python frames per level of nesting here, so against the default recursion limit of
# 1000 the interpreter gives out somewhere near a hundred levels - fewer when the caller
# is already deep in a stack of its own. 40 leaves room for both, and
# test_a_rule_at_the_nesting_limit_still_parses holds it: if a future interpreter spends
# more frames per level, CI says so rather than a control process falling over.
MAX_RULE_LENGTH = 2000
MAX_NESTING_DEPTH = 40

_NUMBER_RE = re.compile(r"\d+(\.\d+)?([eE][+-]?\d+)?")
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class _Token:
    """One lexical unit of a rule.

    Attributes:
        kind (str): one of "number", "name", "operator", "(", ")", ","
        text (str): the matched text
        offset (int): where it started in the rule
    """

    kind: str
    text: str
    offset: int


def tokenise(text):  # noqa: DOC503
    """Split a rule into tokens.

    Args:
        text (str): the rule as written in the control document

    Returns:
        list: the tokens, in order

    Raises:
        RuleSyntaxError: the text contains a character the language has no meaning for
    """
    tokens = []
    position = 0
    while position < len(text):
        character = text[position]
        if character.isspace():
            position += 1
            continue
        if character in "(),":
            tokens.append(_Token(character, character, position))
            position += 1
            continue
        number = _NUMBER_RE.match(text, position)
        if number:
            # A number pattern matches greedily but can stop short: "1e" yields the digit
            # and leaves the "e" to be read as a name, so the rule parses on as "1"
            # followed by something unexpected and the operator is told about a stray
            # identifier rather than the broken literal they actually typed. Anything
            # running straight on from a number is that mistake.
            trailing = _NAME_RE.match(text, number.end())
            if trailing:
                bad = text[position : trailing.end()]
                raise _syntax_error(
                    f"{bad!r} is not a valid number - a number cannot run straight into a name, "
                    f"so add a space or an operator between them",
                    position,
                )
            tokens.append(_Token("number", number.group(), position))
            position = number.end()
            continue
        name = _NAME_RE.match(text, position)
        if name:
            tokens.append(_Token("name", name.group(), position))
            position = name.end()
            continue
        operator = next((candidate for candidate in OPERATORS if text.startswith(candidate, position)), None)
        if operator:
            tokens.append(_Token("operator", operator, position))
            position += len(operator)
            continue
        # Anything else - a quote, a bracket, a dot, an ampersand. Named rather than
        # skipped, because every one of them is somebody expecting a language this is
        # deliberately not.
        raise _syntax_error(f"unexpected character {character!r}", position)
    return tokens


class _Node(Protocol):
    """What every node of a parsed rule offers: its value under a set of bindings."""

    def evaluate(self, bindings) -> float:
        """Compute the node's value.

        Args:
            bindings (dict): name -> value for every name the rule reads

        Returns:
            float: the value; a comparison or a logical operator gives a bool
        """
        ...


@dataclass(frozen=True)
class _Number:
    """A literal value.

    Attributes:
        value (float): the number as written
    """

    value: float

    def evaluate(self, bindings):
        """Return the literal.

        Args:
            bindings (dict): unused; a literal depends on nothing

        Returns:
            float: the value
        """
        return self.value


@dataclass(frozen=True)
class _Name:
    """A reference to a declared input or parameter.

    Attributes:
        identifier (str): the name as written
        offset (int): where it appeared, for a message
    """

    identifier: str
    offset: int

    def evaluate(self, bindings):
        """Look the identifier up in the bindings.

        Args:
            bindings (dict): identifier to number, supplied by the caller each cycle

        Returns:
            float: the bound value

        Raises:
            RuleEvaluationError: the binding is absent, or is not a number
        """
        if self.identifier not in bindings:
            # Parsing already rejected undeclared names, so reaching here means the
            # caller supplied an incomplete table - a stale input, most likely. A
            # runtime failure rather than a configuration one, so the control fails safe.
            raise RuleEvaluationError(f"no value available for {self.identifier!r}")
        value = bindings[self.identifier]
        # Bindings come from InfluxDB, which stores strings and nulls as happily as it
        # stores numbers, so a field whose type nobody checked would otherwise reach
        # float() and escape as a raw ValueError - crashing the control loop instead of
        # failing it safe. A bool is accepted deliberately: InfluxDB has a boolean field
        # type, a control reading one means exactly 1 or 0 by it, and there is nothing
        # ambiguous to guess at. That differs from a bool in a stage's `level:`, which is
        # an operator typo rather than data, and is refused there.
        if not isinstance(value, (int, float, bool)):
            raise RuleEvaluationError(
                f"{self.identifier!r} is {type(value).__name__}, not a number, so the rule cannot be evaluated"
            )
        return float(value)


@dataclass(frozen=True)
class _Unary:
    """A negation.

    Attributes:
        operand (object): the node being negated
    """

    operand: _Node

    def evaluate(self, bindings):
        """Negate the operand.

        Args:
            bindings (dict): identifier to number

        Returns:
            float: the negated value
        """
        return -self.operand.evaluate(bindings)


@dataclass(frozen=True)
class _Binary:
    """An arithmetic or comparison operation.

    Attributes:
        operator (str): the operator text
        left (object): the left operand
        right (object): the right operand
        offset (int): where the operator appeared, for a message
    """

    operator: str
    left: _Node
    right: _Node
    offset: int

    def evaluate(self, bindings):
        """Apply the operator to both operands.

        Args:
            bindings (dict): identifier to number

        Returns:
            float: the result; a comparison yields 1.0 or 0.0

        Raises:
            RuleEvaluationError: the operation cannot produce a value, i.e. a division
                by zero
        """
        left = self.left.evaluate(bindings)
        right = self.right.evaluate(bindings)
        if self.operator in COMPARISONS:
            return 1.0 if COMPARISONS[self.operator](left, right) else 0.0
        if self.operator == "+":
            return left + right
        if self.operator == "-":
            return left - right
        if self.operator == "*":
            return left * right
        if right == 0:
            raise RuleEvaluationError(f"division by zero at offset {self.offset}")
        return left / right


@dataclass(frozen=True)
class _Not:
    """A logical negation.

    Attributes:
        operand (object): the node whose truth is inverted
    """

    operand: _Node

    def evaluate(self, bindings):
        """Return the inverse truth of the operand.

        Args:
            bindings (dict): identifier to number

        Returns:
            float: 1.0 when the operand is zero, 0.0 otherwise
        """
        return 0.0 if self.operand.evaluate(bindings) else 1.0


@dataclass(frozen=True)
class _Logical:
    """A short-circuiting ``and`` or ``or``.

    Attributes:
        operator (str): "and" or "or"
        left (object): the left operand
        right (object): the right operand
    """

    operator: str
    left: _Node
    right: _Node

    def evaluate(self, bindings):
        """Combine both sides, evaluating the right only when it can change the answer.

        Short-circuiting is what lets a rule guard its own arithmetic: in
        ``divisor != 0 and total / divisor > 5`` the division is never reached when the
        divisor is zero, so the guard the operator wrote actually works.

        Args:
            bindings (dict): identifier to number

        Returns:
            float: 1.0 or 0.0, never one of the operands - a rule is arithmetic, and
                Python's value-returning semantics would leak a non-truth value into a
                sum
        """
        left = self.left.evaluate(bindings)
        if self.operator == "and":
            if not left:
                return 0.0
            return 1.0 if self.right.evaluate(bindings) else 0.0
        if left:
            return 1.0
        return 1.0 if self.right.evaluate(bindings) else 0.0


@dataclass(frozen=True)
class _Call:
    """One of the five permitted functions.

    Attributes:
        function (str): the function name
        arguments (tuple): the argument nodes
        offset (int): where the call appeared, for a message
    """

    function: str
    arguments: tuple
    offset: int

    def evaluate(self, bindings):
        """Apply the function to its arguments.

        ``if`` evaluates its condition first and only the branch it selects, so a rule
        like ``if(divisor == 0, 0, total / divisor)`` is usable as a guard rather than
        raising from the branch it was written to avoid.

        Args:
            bindings (dict): identifier to number

        Returns:
            float: the function's result

        Raises:
            RuleEvaluationError: a clamp was given bounds the wrong way round
        """
        if self.function == "if":
            condition = self.arguments[0].evaluate(bindings)
            chosen = self.arguments[1] if condition else self.arguments[2]
            return chosen.evaluate(bindings)
        values = [argument.evaluate(bindings) for argument in self.arguments]
        # **A nan must come out of these, not be quietly dropped by them.** Arithmetic
        # propagates one on its own, and the controller checks the finished rule before the
        # PID sees it - but `min`, `max` and `clamp` are comparisons, and every comparison
        # against nan is False. `max(18.0, nan)` is 18.0 and `clamp(nan, 0, 100)` is 0.0, so
        # a garbage reading came out of the worked example's own `max(target, dew + 5)` as a
        # plausible setpoint and the last line of defence never saw it. Worse, `min` happened
        # to propagate where `max` did not, so the same reading gave different answers
        # depending on the order the operator wrote the arguments in.
        if any(isinstance(value, float) and math.isnan(value) for value in values):
            return math.nan
        if self.function == "min":
            return min(values)
        if self.function == "max":
            return max(values)
        if self.function == "abs":
            return abs(values[0])
        value, lower, upper = values
        # Bounds the wrong way round would otherwise return the lower bound for every
        # input, which looks like a working clamp and is not.
        if lower > upper:
            raise RuleEvaluationError(f"clamp lower bound {lower} is above its upper bound {upper}")
        return max(lower, min(value, upper))


def _render_names(values):
    """Render declared identifiers for a message, safely and in a stable order.

    The names come from a control document, which an MCP client can write, so one
    containing a newline would otherwise write its own line into the journal and into
    any connected client's output - the rule AGENTS.md states for external values, which
    this message was breaking. Sorting by ``repr`` also gives a total order if a name is
    ever something other than a string.

    ``toinflux.controls`` has its own copy of this for the same reason. They are
    deliberately separate for now because the two modules do not yet import one another;
    when the control store starts parsing rules they meet, and the pair should collapse
    into one shared helper rather than becoming three.

    Args:
        values (collections.abc.Iterable): the declared identifiers

    Returns:
        str: a comma-separated, quoted, safely-ordered list, or "nothing" when empty
    """
    return ", ".join(repr(value) for value in sorted(values, key=repr)) or "nothing"


def _arity_phrase(minimum, maximum):
    """Describe how many arguments a function wants, for an error message.

    Split out and covering the bounded-range case, which no current function has: the
    previous version emitted a literal "..." for it, so the first function added with a
    range like 1-3 would have told an operator it "takes ... argument(s)". Cheaper to
    write the branch now than to leave a placeholder waiting in a message.

    Args:
        minimum (int): the fewest arguments accepted
        maximum (int or None): the most accepted, or None when unbounded

    Returns:
        str: a phrase reading naturally after the function name
    """
    if maximum is None:
        return f"{minimum} or more arguments"
    if maximum == minimum:
        return f"{minimum} argument{'' if minimum == 1 else 's'}"
    return f"{minimum} to {maximum} arguments"


class _Parser:
    """Recursive descent over a rule's tokens.

    One method per precedence level, lowest first, each consuming the level above it.
    The order is Python's - ``or`` < ``and`` < ``not`` < comparison < ``+ -`` < ``* /`` <
    unary minus - because anyone writing a rule already has that order in their fingers,
    and a language that looked like Python but bound differently would be worse than one
    that looked nothing like it.
    """

    def __init__(self, text, allowed_names):  # noqa: DOC503
        """Prepare to parse one rule.

        Args:
            text (str): the rule as written
            allowed_names (collections.abc.Container): identifiers the control declared

        Raises:
            RuleSyntaxError: the rule is longer than MAX_RULE_LENGTH
        """
        if len(text) > MAX_RULE_LENGTH:
            raise _syntax_error(f"a rule may be at most {MAX_RULE_LENGTH} characters, got {len(text)}", 0)
        self.text = text
        self.tokens = tokenise(text)
        self.allowed_names = allowed_names
        self.position = 0
        # Starts below zero because the outermost expression is not nesting: the first
        # call brings this to 0, so the limit counts brackets rather than being one
        # stricter than it reads.
        self.depth = -1

    def peek(self):
        """Return the next token without consuming it.

        Returns:
            _Token or None: the next token, or None at the end of the rule
        """
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def take(self):  # noqa: DOC503
        """Consume and return the next token.

        Returns:
            _Token: the token consumed

        Raises:
            RuleSyntaxError: the rule ended where something was expected
        """
        token = self.peek()
        if token is None:
            raise _syntax_error("the rule ends unexpectedly", len(self.text))
        self.position += 1
        return token

    def _at_keyword(self, keyword):
        """Whether the next token is a particular keyword.

        Args:
            keyword (str): the keyword to test for

        Returns:
            bool: True when the next token is that keyword
        """
        token = self.peek()
        return token is not None and token.kind == "name" and token.text == keyword

    def _at_kind(self, kind):
        """Whether the next token is of a particular kind.

        Args:
            kind (str): the kind to test for, such as ``(``

        Returns:
            bool: True when the next token is of that kind
        """
        token = self.peek()
        return token is not None and token.kind == kind

    def _at_operator(self, operators):
        """Whether the next token is one of a set of operators.

        Args:
            operators (tuple): the operator texts to test for

        Returns:
            bool: True when the next token is one of them
        """
        token = self.peek()
        return token is not None and token.kind == "operator" and token.text in operators

    def _descend(self, offset):  # noqa: DOC503
        """Count one level of nesting, refusing to go deeper than the limit.

        Recursive descent recurses, so nesting depth is stack depth. Unbounded, a rule
        of a few thousand opening brackets exhausts the interpreter's stack and raises
        RecursionError, which is not a RuleSyntaxError and so escapes as a crash rather
        than a report about a bad rule.

        Args:
            offset (int): where in the rule the descent happens, for the message

        Raises:
            RuleSyntaxError: the expression nests deeper than MAX_NESTING_DEPTH
        """
        self.depth += 1
        if self.depth > MAX_NESTING_DEPTH:
            raise _syntax_error(f"expression nests more than {MAX_NESTING_DEPTH} levels deep", offset)

    def parse(self):  # noqa: DOC503
        """Parse the whole rule and insist nothing is left over.

        Returns:
            object: the root node

        Raises:
            RuleSyntaxError: the rule is empty, malformed, or has trailing text
        """
        if not self.tokens:
            raise _syntax_error("the rule is empty", 0)
        node = self.expression()
        leftover = self.peek()
        if leftover is not None:
            # Reported rather than ignored: trailing text means the rule says something
            # other than the operator thought, and silently using the first half is the
            # worst of the three options.
            raise _syntax_error(f"unexpected {leftover.text!r} after a complete expression", leftover.offset)
        return node

    def expression(self):
        """Parse an ``or`` chain, the lowest precedence level.

        Returns:
            object: the node
        """
        token = self.peek()
        self._descend(token.offset if token else len(self.text))
        try:
            node = self.conjunction()
            while self._at_keyword("or"):
                self.take()
                node = _Logical("or", node, self.conjunction())
            return node
        finally:
            self.depth -= 1

    def conjunction(self):
        """Parse an ``and`` chain.

        Returns:
            object: the node
        """
        node = self.negation()
        while self._at_keyword("and"):
            self.take()
            node = _Logical("and", node, self.negation())
        return node

    def negation(self):
        """Parse ``not``, which binds tighter than ``and`` and looser than a comparison.

        Returns:
            object: the node
        """
        if self._at_keyword("not"):
            token = self.take()
            # The third recursive route, and the one missed first time round. `not not
            # not ...` recurses here without passing through expression() or unary(), so
            # guarding those two left this one bounded only by the interpreter's stack.
            self._descend(token.offset)
            try:
                return _Not(self.negation())
            finally:
                self.depth -= 1
        return self.comparison()

    def comparison(self):  # noqa: DOC503
        """Parse an optional comparison between two sums.

        Deliberately non-associative: ``a < b < c`` is refused rather than read as
        Python's chain or as C's ``(a < b) < c``. Both readings are defensible and they
        disagree, so a rule that could mean either is a rule nobody should have to guess
        about.

        Returns:
            object: the node

        Raises:
            RuleSyntaxError: two comparisons appear in a row
        """
        node = self.sum()
        if self._at_operator(tuple(COMPARISONS)):
            token = self.take()
            node = _Binary(token.text, node, self.sum(), token.offset)
            if self._at_operator(tuple(COMPARISONS)):
                # Taken rather than peeked: the rule is refused either way, and take() cannot
                # return nothing.
                following = self.take()
                raise _syntax_error(
                    f"cannot chain comparisons - write 'a < b and b < c' instead of 'a < b {following.text} c'",
                    following.offset,
                )
        return node

    def sum(self):
        """Parse addition and subtraction.

        Returns:
            object: the node
        """
        node = self.product()
        while self._at_operator(("+", "-")):
            token = self.take()
            node = _Binary(token.text, node, self.product(), token.offset)
        return node

    def product(self):
        """Parse multiplication and division.

        Returns:
            object: the node
        """
        node = self.unary()
        while self._at_operator(("*", "/")):
            token = self.take()
            node = _Binary(token.text, node, self.unary(), token.offset)
        return node

    def unary(self):
        """Parse a leading minus.

        Returns:
            object: the node
        """
        if self._at_operator(("-",)):
            token = self.take()
            # Counted as nesting in its own right: `- - - -...` recurses here without
            # ever passing through expression(), so guarding only there would leave this
            # path unbounded.
            self._descend(token.offset)
            try:
                return _Unary(self.unary())
            finally:
                self.depth -= 1
        return self.primary()

    def primary(self):  # noqa: DOC503
        """Parse a number, a name, a call, or a parenthesised expression.

        Returns:
            object: the node

        Raises:
            RuleSyntaxError: the token cannot start an expression
        """
        token = self.take()
        if token.kind == "number":
            return _Number(float(token.text))
        if token.kind == "(":
            node = self.expression()
            closing = self.take()
            if closing.kind != ")":
                raise _syntax_error(f"expected ')' but found {closing.text!r}", closing.offset)
            return node
        if token.kind == "name":
            return self._name_or_call(token)
        raise _syntax_error(f"{token.text!r} cannot start an expression", token.offset)

    def _name_or_call(self, token):  # noqa: DOC503
        """Resolve a name token to a binding reference or a function call.

        Args:
            token (_Token): the name token already consumed

        Returns:
            object: the node

        Raises:
            RuleSyntaxError: the name is a keyword in the wrong place, an unknown
                function, or an identifier the control never declared
        """
        if token.text in KEYWORDS:
            raise _syntax_error(f"{token.text!r} is an operator and cannot be used here", token.offset)
        if self._at_kind("("):
            return self._call(token)
        if token.text not in self.allowed_names:
            # Caught here rather than at evaluation, so an operator sees it at
            # --check-config rather than when a control first tries to run.
            raise _syntax_error(
                f"unknown name {token.text!r} (declared: {_render_names(self.allowed_names)})",
                token.offset,
            )
        return _Name(token.text, token.offset)

    def _call(self, token):  # noqa: DOC503
        """Parse a function call and check its arity.

        Args:
            token (_Token): the function's name token

        Returns:
            _Call: the node

        Raises:
            RuleSyntaxError: the function is not one of the permitted set, or was given
                the wrong number of arguments
        """
        if token.text not in FUNCTION_ARITY:
            raise _syntax_error(
                f"unknown function {token.text!r} (available: {render_values(FUNCTION_ARITY)})",
                token.offset,
            )
        self.take()
        arguments = []
        if not (self._at_kind(")")):
            arguments.append(self.expression())
            while self._at_kind(","):
                self.take()
                arguments.append(self.expression())
        closing = self.take()
        if closing.kind != ")":
            raise _syntax_error(f"expected ')' or ',' but found {closing.text!r}", closing.offset)

        minimum, maximum = FUNCTION_ARITY[token.text]
        if len(arguments) < minimum or (maximum is not None and len(arguments) > maximum):
            raise _syntax_error(
                f"{token.text}() takes {_arity_phrase(minimum, maximum)}, got {len(arguments)}",
                token.offset,
            )
        return _Call(token.text, tuple(arguments), token.offset)


@dataclass(frozen=True)
class Rule:
    """A parsed rule, ready to evaluate as often as a control cycles.

    Parsing happens once at load. A control loop runs every cycle for months, and
    re-parsing the same text each time would turn a configuration error into a runtime
    one and do needless work besides.

    Attributes:
        source (str): the rule exactly as the operator wrote it, for messages
        root (object): the parsed expression tree
    """

    source: str
    root: _Node

    def evaluate(self, bindings):  # noqa: DOC502
        """Compute the rule's value for one set of inputs.

        Args:
            bindings (dict): identifier to number, covering every name the rule reads -
                a missing one is a RuleEvaluationError rather than a silent zero

        Returns:
            float: the rule's value; a rule used as a gate is true when this is non-zero

        Raises:
            RuleEvaluationError: a binding was missing, or the arithmetic could not
                produce a value
        """
        return float(self.root.evaluate(bindings))

    def bind(self, bindings, free):
        """Return this rule with every name but one fixed, to evaluate many times over that one.

        **Each part that does not read ``free`` is worked out once, here**, and stands as its
        value from then on, so a planner asking for a penalty at many readings under
        the same inputs walks only what the reading changes. A part that fails here is kept as
        written, not reported: the rule may never reach it, as in the branch ``if`` does not
        take, and where it does it fails then, as it would have unbound.

        Args:
            bindings (dict): identifier to number for every name the rule reads but ``free``
            free (str): the name left to vary

        Returns:
            BoundRule: the rule, to evaluate at a value of ``free``
        """
        root = _fold(self.root, bindings, free)
        others = _reads(root) - {free}
        return BoundRule(self.source, root, free, dict(bindings) if others else None)


@dataclass(frozen=True)
class BoundRule:
    """A rule with every name but one fixed, from :meth:`Rule.bind`.

    Attributes:
        source (str): the rule exactly as the operator wrote it, for messages
        root (object): the expression tree, each part not reading ``free`` replaced by its value
        free (str): the name left to vary
        bindings (dict or None): the bindings it was bound with, where a part that failed to
            fold still reads them; None where it reads ``free`` alone
    """

    source: str
    root: _Node
    free: str
    bindings: dict | None = None

    def evaluate(self, value):  # noqa: DOC502
        """Compute the rule's value with ``free`` at a value, as :meth:`Rule.evaluate` would.

        Args:
            value (float): the value of ``free``

        Returns:
            float: the rule's value

        Raises:
            RuleEvaluationError: the arithmetic could not produce a value, or a part that
                failed to fold fails again
        """
        if self.bindings is None:
            return float(self.root.evaluate({self.free: value}))
        return float(self.root.evaluate({**self.bindings, self.free: value}))


def _reads(node):
    """Return every name an expression tree reads.

    Args:
        node (object): the tree

    Returns:
        set: the identifiers
    """
    if isinstance(node, _Name):
        return {node.identifier}
    if isinstance(node, _Number):
        return set()
    if isinstance(node, (_Unary, _Not)):
        return _reads(node.operand)
    if isinstance(node, (_Binary, _Logical)):
        return _reads(node.left) | _reads(node.right)
    return set().union(*(_reads(argument) for argument in node.arguments))


def _fold(node, bindings, free):
    """Return a tree with each part that does not read ``free`` replaced by its value.

    A part whose evaluation fails is kept as it is, to fail where and if the rule reaches it.

    Args:
        node (object): the tree
        bindings (dict): identifier to number
        free (str): the name left to vary

    Returns:
        object: the folded tree, which evaluates as ``node`` does wherever ``free`` is bound
    """
    if free not in _reads(node):
        try:
            return _Number(node.evaluate(bindings))
        except RuleEvaluationError:
            return node
    if isinstance(node, (_Unary, _Not)):
        return dataclasses.replace(node, operand=_fold(node.operand, bindings, free))
    if isinstance(node, (_Binary, _Logical)):
        return dataclasses.replace(node, left=_fold(node.left, bindings, free), right=_fold(node.right, bindings, free))
    if isinstance(node, _Call):
        return dataclasses.replace(
            node, arguments=tuple(_fold(argument, bindings, free) for argument in node.arguments)
        )
    return node


def parse_rule(text, allowed_names=()):  # noqa: DOC503
    """Parse one rule, resolving its names against what the control declared.

    ``allowed_names`` is normalised to a frozenset here rather than used as given: the
    parser both tests membership and lists it in an error message, so a one-shot iterable
    would be consumed by the first failure and report nothing afterwards.

    A bare string is refused rather than accepted. It satisfies every iterable contract
    and iterates one character at a time, so ``allowed_names="target"`` would silently
    declare ``t``, ``a``, ``r``, ``g`` and ``e`` as valid names and accept a rule the
    control never meant to allow.

    Args:
        text (str): the rule as written in the control document
        allowed_names (collections.abc.Iterable): identifiers the control declared as
            inputs or parameters

    Returns:
        Rule: the parsed rule

    Raises:
        RuleSyntaxError: the rule does not parse, or names something undeclared
        ConfigError: ``allowed_names`` is a bare string, or is not a collection at all
    """
    if not isinstance(text, str):
        raise _syntax_error(f"a rule must be text, got {type(text).__name__}", 0)
    if isinstance(allowed_names, str):
        raise ConfigError(
            f"allowed_names must be a collection of identifiers, not the string {allowed_names!r} - "
            f"a string would declare each of its characters as a separate name"
        )
    try:
        declared = frozenset(allowed_names)
    except TypeError as exc:
        # Reachable from real configuration rather than only from a coding slip: a
        # control document with no `inputs:` section yields None here, and this function
        # turns every other input problem into a typed error rather than a crash.
        raise ConfigError(
            f"allowed_names must be a collection of identifiers, got {type(allowed_names).__name__}"
        ) from exc
    try:
        root = _Parser(text, declared).parse()
    except RecursionError as exc:
        # Belt and braces. MAX_NESTING_DEPTH is the real defence and should mean this is
        # unreachable, but the cost of being wrong is a raw RecursionError escaping into
        # a control process, and the text comes from a file an MCP client can write. A
        # bound that turns out to be one interpreter release too generous should still
        # produce a report about a bad rule rather than a crash.
        raise _syntax_error("the rule nests too deeply to parse", 0) from exc
    return Rule(source=text, root=root)
