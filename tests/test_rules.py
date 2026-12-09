"""Unit tests for toinflux.rules (the control rule language).

Two things are being asserted here, and they pull in different directions. The language
has to be expressive enough for a real control rule, and small enough that there is
provably no way out of it - no attribute access, no strings, no imports, no calls beyond
a fixed table. The second half is why so many of these tests assert that something is
*refused*.
"""

import math
import sys
import pytest
from toinflux.exceptions import ConfigError
from toinflux.rules import (
    FUNCTION_ARITY,
    _arity_phrase,
    MAX_NESTING_DEPTH,
    MAX_RULE_LENGTH,
    Rule,
    RuleEvaluationError,
    RuleSyntaxError,
    parse_rule,
    tokenise,
)

NAMES = frozenset({"target", "dew", "outside", "grid_co2", "total", "divisor", "a", "b", "c"})


def evaluate(text, **bindings):
    """Parse and evaluate a rule in one step.

    Args:
        text (str): the rule
        **bindings: the values to evaluate it against

    Returns:
        float: the rule's value
    """
    return parse_rule(text, NAMES).evaluate(bindings)


class TestTheDocumentedExamples:
    """The rules the design note shows. If these stop working the documentation is
    wrong, which is worse than the code being wrong because nobody checks it."""

    def test_the_dew_point_floor(self):
        # "the greater of the user's target or dew point plus five degrees"
        assert evaluate("max(target, dew + 5)", target=18, dew=16) == 21
        assert evaluate("max(target, dew + 5)", target=18, dew=10) == 18

    def test_capping_the_ladder_on_grid_carbon(self):
        assert evaluate("if(grid_co2 > 300, 750, 2250)", grid_co2=400) == 750
        assert evaluate("if(grid_co2 > 300, 750, 2250)", grid_co2=100) == 2250

    def test_a_gate_on_the_outside_temperature(self):
        assert evaluate("outside < 15", outside=10) == 1.0
        assert evaluate("outside < 15", outside=20) == 0.0


class TestArithmetic:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("1 + 2", 3),
            ("5 - 2", 3),
            ("2 * 3", 6),
            ("7 / 2", 3.5),
            ("1 + 2 * 3", 7),
            ("(1 + 2) * 3", 9),
            ("-3 + 1", -2),
            ("- -3", 3),
            ("2.5 * 2", 5),
            ("1e3 / 10", 100),
        ],
    )
    def test_precedence_and_literals(self, text, expected):
        assert evaluate(text) == expected

    def test_division_by_zero_is_a_runtime_failure_not_a_crash(self):
        # Not a ConfigError: the rule is well-formed and the configuration is fine, this
        # evaluation just cannot produce a value. The control's fail-safe handles it.
        with pytest.raises(RuleEvaluationError):
            evaluate("total / divisor", total=1, divisor=0)

    def test_an_evaluation_failure_is_not_a_config_error(self):
        # The distinction decides what a caller does: refuse to start, or fail safe and
        # carry on. Asserted directly because both inherit ToInfluxError.
        with pytest.raises(RuleEvaluationError) as exc:
            evaluate("total / divisor", total=1, divisor=0)
        assert not isinstance(exc.value, ConfigError)


class TestComparisons:
    @pytest.mark.parametrize(
        "text,expected",
        [("1 < 2", 1), ("2 < 1", 0), ("2 <= 2", 1), ("3 > 2", 1), ("2 >= 3", 0), ("1 == 1", 1), ("1 != 1", 0)],
    )
    def test_a_comparison_yields_one_or_zero(self, text, expected):
        # Truth is a number here, so there is no boolean type to coerce anywhere.
        assert evaluate(text) == expected

    def test_a_comparison_binds_looser_than_arithmetic(self):
        assert evaluate("1 + 1 == 2") == 1.0

    def test_chained_comparisons_are_refused_rather_than_guessed_at(self):
        # Python reads a < b < c as a chain; C reads it as (a < b) < c. Both are
        # defensible and they disagree, so a rule that could mean either is refused.
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("a < b < c", NAMES)
        assert "chain" in str(exc.value)
        assert "and" in str(exc.value)


class TestBooleanOperators:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("1 and 1", 1),
            ("1 and 0", 0),
            ("0 or 1", 1),
            ("0 or 0", 0),
            ("not 0", 1),
            ("not 1", 0),
            ("not 0 and 1", 1),
        ],
    )
    def test_truth_tables(self, text, expected):
        assert evaluate(text) == expected

    def test_or_binds_looser_than_and(self):
        # 1 or (0 and 0) is 1; (1 or 0) and 0 is 0. Python's order, which is what anyone
        # writing one of these expects.
        assert evaluate("1 or 0 and 0") == 1.0

    def test_not_binds_tighter_than_and(self):
        assert evaluate("not 0 and 0") == 0.0

    def test_comparisons_bind_tighter_than_and(self):
        assert evaluate("outside < 15 and grid_co2 < 300", outside=10, grid_co2=200) == 1.0
        assert evaluate("outside < 15 and grid_co2 < 300", outside=10, grid_co2=400) == 0.0

    def test_and_returns_a_truth_value_not_an_operand(self):
        # Python would return 7 here. A rule is arithmetic, so a non-truth value leaking
        # out of a gate and into a sum is exactly the confusion to avoid.
        assert evaluate("1 and 7") == 1.0

    def test_or_returns_a_truth_value_not_an_operand(self):
        assert evaluate("7 or 0") == 1.0

    def test_and_short_circuits_so_a_rule_can_guard_its_own_arithmetic(self):
        # The whole point of short-circuiting here: the operator wrote a guard, and it
        # has to actually guard.
        assert evaluate("divisor != 0 and total / divisor > 5", total=100, divisor=0) == 0.0

    def test_or_short_circuits_too(self):
        assert evaluate("divisor == 0 or total / divisor > 5", total=100, divisor=0) == 1.0


class TestFunctions:
    def test_min_and_max_take_any_number_of_arguments(self):
        assert evaluate("min(3, 1, 2)") == 1
        assert evaluate("max(3, 1, 2)") == 3

    def test_abs_clamp_and_if(self):
        assert evaluate("abs(0 - 4)") == 4
        assert evaluate("clamp(30, 5, 25)") == 25
        assert evaluate("clamp(1, 5, 25)") == 5
        assert evaluate("clamp(10, 5, 25)") == 10
        assert evaluate("if(1, 2, 3)") == 2
        assert evaluate("if(0, 2, 3)") == 3

    def test_if_evaluates_only_the_branch_it_chooses(self):
        # Same reasoning as short-circuiting: a rule using if() as a guard must not
        # evaluate the branch it was written to avoid.
        assert evaluate("if(divisor == 0, 0, total / divisor)", total=1, divisor=0) == 0

    def test_clamp_with_inverted_bounds_is_refused_at_evaluation(self):
        # Silently returning the lower bound for every input looks like a working clamp
        # and is not, which is worse than failing.
        with pytest.raises(RuleEvaluationError):
            evaluate("clamp(10, 25, 5)")

    @pytest.mark.parametrize("text", ["max(1)", "abs(1, 2)", "clamp(1, 2)", "if(1, 2)", "abs()"])
    def test_the_wrong_number_of_arguments_is_refused(self, text):
        with pytest.raises(RuleSyntaxError):
            parse_rule(text, NAMES)

    def test_an_unknown_function_lists_the_ones_that_exist(self):
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("sqrt(4)", NAMES)
        message = str(exc.value)
        assert "sqrt" in message
        for available in FUNCTION_ARITY:
            assert available in message


class TestNames:
    def test_a_declared_name_resolves(self):
        assert evaluate("target", target=18) == 18

    def test_an_undeclared_name_is_refused_when_the_rule_is_parsed(self):
        # Caught at --check-config rather than at three in the morning when a control
        # first tries to run.
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("humidity", NAMES)
        assert "humidity" in str(exc.value)

    def test_the_refusal_says_what_was_declared(self):
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("humidity", {"target", "dew"})
        assert "target" in str(exc.value) and "dew" in str(exc.value)

    def test_a_declared_name_cannot_forge_a_line_in_the_error(self):
        # Declared names come from a control document an MCP client can write, and this
        # message lists them. The same rule AGENTS.md states for a lock name arriving over
        # MQTT, and the same fix already made in the control store - applied here late,
        # because the lesson did not travel between two modules that do not import
        # each other.
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("humidity", {"inside", "bad\nWARNING forged"})
        message = str(exc.value)
        assert "forged" in message
        assert "\n" not in message
        assert "\\n" in message

    def test_a_rule_with_nothing_declared_says_so_rather_than_showing_an_empty_list(self):
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("target", set())
        assert "nothing" in str(exc.value)

    def test_a_name_the_binding_lacks_at_runtime_fails_safe_rather_than_silently(self):
        rule = parse_rule("target + 1", NAMES)
        with pytest.raises(RuleEvaluationError) as exc:
            rule.evaluate({})
        assert "target" in str(exc.value)

    @pytest.mark.parametrize("value", ["hello", None, [1], {"a": 1}, object()])
    def test_a_binding_that_is_not_a_number_fails_safe_rather_than_crashing(self, value):
        # Bindings come from InfluxDB, which stores strings and nulls as happily as
        # numbers. Unchecked, a string field reached float() and escaped as a raw
        # ValueError, taking the control loop down instead of failing it safe.
        rule = parse_rule("target + 1", NAMES)
        with pytest.raises(RuleEvaluationError) as exc:
            rule.evaluate({"target": value})
        assert "target" in str(exc.value)
        assert type(value).__name__ in str(exc.value)

    def test_a_boolean_binding_is_accepted_as_one_or_zero(self):
        # Deliberately different from a bool in a stage's `level:`, which is refused.
        # There a bool is an operator typo; here it is data - InfluxDB has a boolean
        # field type, and a control reading one means exactly 1 or 0 by it.
        rule = parse_rule("target", NAMES)
        assert rule.evaluate({"target": True}) == 1.0
        assert rule.evaluate({"target": False}) == 0.0

    @pytest.mark.parametrize("keyword", ["and", "or", "not"])
    def test_an_operator_cannot_be_used_as_a_name(self, keyword):
        with pytest.raises(RuleSyntaxError):
            parse_rule(keyword, NAMES | {keyword})


class TestTheLanguageHasNoWayOut:
    """The security half. Each of these is a thing a Python-based evaluator would accept
    and this grammar has no production for, so they fail at the tokeniser or the parser
    rather than being blocked by a deny-list that has to be kept complete."""

    @pytest.mark.parametrize(
        "text",
        [
            "__import__('os')",
            "target.__class__",
            "target.real",
            "[1, 2]",
            "target[0]",
            "'a string'",
            '"a string"',
            "{1: 2}",
            "lambda: 1",
            "target = 1",
            "target; target",
            "1 ** 2",
            "1 | 2",
            "1 & 2",
            "target if 1 else 2",
            "f'{target}'",
            "#comment",
            "1 @ 2",
            "target\\ntarget",
        ],
    )
    def test_anything_outside_the_grammar_is_refused(self, text):
        with pytest.raises(RuleSyntaxError):
            parse_rule(text, NAMES)

    def test_declared_names_given_as_a_bare_string_are_refused(self):
        # A string satisfies every iterable contract and iterates one character at a
        # time, so this would silently declare 't', 'a', 'r', 'g' and 'e' as names and
        # accept a rule the control never meant to allow.
        with pytest.raises(ConfigError) as exc:
            parse_rule("t + a", "target")
        assert "string" in str(exc.value)

    @pytest.mark.parametrize("value", [None, 42, object()])
    def test_declared_names_that_are_not_a_collection_are_reported_not_crashed(self, value):
        # Reachable from real configuration rather than only from a coding slip: a control
        # document with no `inputs:` section yields None here, and every other input
        # problem in this function becomes a typed error rather than a raw TypeError.
        with pytest.raises(ConfigError) as exc:
            parse_rule("1", value)
        assert type(value).__name__ in str(exc.value)

    def test_declared_names_may_be_any_iterable(self):
        # Normalised on the way in, so a one-shot iterable is not consumed by the first
        # membership test and then absent from the error message.
        rule = parse_rule("target", (name for name in ["target", "dew"]))
        assert rule.evaluate({"target": 18.0, "dew": 9.0}) == 18.0

    def test_a_one_shot_iterable_still_lists_the_declared_names_on_failure(self):
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("humidity", (name for name in ["target", "dew"]))
        assert "target" in str(exc.value) and "dew" in str(exc.value)

    def test_a_rule_must_be_text(self):
        with pytest.raises(RuleSyntaxError):
            parse_rule({"not": "a rule"}, NAMES)

    def test_a_syntax_error_is_a_config_error(self):
        # It stops the control from starting and waiting will not fix it, which is what
        # ConfigError means everywhere else in the project.
        with pytest.raises(ConfigError):
            parse_rule("1 +", NAMES)


class TestErrorsPointAtTheProblem:
    def test_an_error_carries_the_offset(self):
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("1 + $", NAMES)
        assert exc.value.offset == 4

    def test_the_offset_is_in_the_message_too(self):
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("1 + $", NAMES)
        assert "offset 4" in str(exc.value)

    def test_an_empty_rule_says_so(self):
        with pytest.raises(RuleSyntaxError, match="empty"):
            parse_rule("   ", NAMES)

    def test_trailing_text_is_refused_rather_than_ignored(self):
        # Using the first half of a rule the operator did not write is the worst of the
        # available options.
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("1 + 1 2", NAMES)
        assert "after a complete expression" in str(exc.value)

    def test_an_unclosed_bracket_is_reported(self):
        with pytest.raises(RuleSyntaxError):
            parse_rule("max(1, 2", NAMES)

    def test_an_unexpected_character_is_named(self):
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule("1 ? 2", NAMES)
        assert "?" in str(exc.value)


class TestTokeniser:
    def test_whitespace_is_not_significant(self):
        assert evaluate("  1   +\t2  ") == 3

    def test_two_character_operators_are_not_split(self):
        # "<=" must never be read as "<" followed by a stray "=".
        assert [token.text for token in tokenise("a <= b")] == ["a", "<=", "b"]

    def test_offsets_point_into_the_original_text(self):
        tokens = tokenise("1 + 22")
        assert [token.offset for token in tokens] == [0, 2, 4]


class TestParsingHappensOnce:
    def test_a_parsed_rule_is_reusable(self):
        # A control loop runs this every cycle for months; re-parsing each time would do
        # needless work and turn a config error into a runtime one.
        rule = parse_rule("target * 2", NAMES)
        assert rule.evaluate({"target": 2}) == 4
        assert rule.evaluate({"target": 3}) == 6

    def test_a_rule_keeps_the_text_as_written(self):
        rule = parse_rule("max(target, dew + 5)", NAMES)
        assert isinstance(rule, Rule)
        assert rule.source == "max(target, dew + 5)"

    def test_evaluation_always_produces_a_float(self):
        # One numeric type out, so a caller never has to care whether a rule happened to
        # be all-integer this cycle.
        value = evaluate("1 + 1")
        assert isinstance(value, float)
        assert not math.isnan(value)


class TestBounds:
    """A rule is external input, so its cost has to be bounded before it is parsed.

    Recursive descent recurses: nesting depth is stack depth. Unbounded, a few thousand
    opening brackets exhaust the interpreter and raise RecursionError - which is not a
    RuleSyntaxError, so it escapes as a crash in whatever was parsing rather than being
    reported as the bad rule it is.
    """

    def test_a_rule_at_the_nesting_limit_still_parses(self):
        # This is the test that keeps MAX_NESTING_DEPTH honest. The limit was set from a
        # measurement - roughly ten Python frames per level against the default
        # recursion limit - so if a future interpreter spends more frames per level, this
        # fails in CI rather than a control process falling over in the field.
        text = "(" * MAX_NESTING_DEPTH + "1" + ")" * MAX_NESTING_DEPTH
        assert parse_rule(text, NAMES).evaluate({}) == 1.0

    def test_one_level_past_the_limit_is_refused(self):
        depth = MAX_NESTING_DEPTH + 1
        with pytest.raises(RuleSyntaxError, match="nests more than"):
            parse_rule("(" * depth + "1" + ")" * depth, NAMES)

    @pytest.mark.parametrize(
        "shape,build",
        [
            ("brackets", lambda n: "(" * n + "1" + ")" * n),
            ("unary minus", lambda n: "-" * n + "1"),
            ("call arguments", lambda n: "abs(" * n + "1" + ")" * n),
            ("not", lambda n: "not " * n + "1"),
        ],
    )
    def test_every_recursive_route_is_bounded_by_the_depth_guard(self, shape, build):
        """Each of these recurses by a different route, and each route needs its own
        guard: brackets and call arguments through expression(), repeated minus through
        unary(), repeated not through negation().

        Sized just past the depth limit rather than arbitrarily large, and the message is
        asserted rather than only the exception type. The first version of this test used
        five hundred repetitions, which put two of the four cases over MAX_RULE_LENGTH -
        so they were refused by the *length* guard while claiming to prove the *depth*
        guard, and passed without ever exercising it. Both guards raise the same type,
        which is exactly why the type alone proves nothing here.
        """
        text = build(MAX_NESTING_DEPTH + 1)
        assert len(text) <= MAX_RULE_LENGTH, "this case is being caught by the length guard instead"
        with pytest.raises(RuleSyntaxError, match="nests more than"):
            parse_rule(text, NAMES)

    def test_a_wide_shallow_rule_is_not_mistaken_for_a_deep_one(self):
        # The limit measures nesting, not size. Every argument of a call is its own
        # expression, so a counter that only ever went up would refuse this - 60 siblings
        # at a nesting depth of two - and an operator would be told their perfectly flat
        # rule was too deeply nested.
        arguments = ", ".join(["1"] * 60)
        assert parse_rule(f"min({arguments})", NAMES).evaluate({}) == 1.0

    def test_a_long_flat_sum_is_not_mistaken_for_a_deep_one(self):
        # Same property by the other route: repeated binary operators at one level.
        assert parse_rule(" + ".join(["1"] * 60), NAMES).evaluate({}) == 60.0

    def test_an_overlong_rule_is_refused_before_it_is_parsed(self):
        with pytest.raises(RuleSyntaxError, match="at most"):
            parse_rule("1 + " * MAX_RULE_LENGTH + "1", NAMES)

    def test_a_rule_of_ordinary_length_is_unaffected(self):
        assert parse_rule("max(target, dew + 5)", NAMES).evaluate({"target": 18, "dew": 16}) == 21


def _current_stack_depth():
    """Count the frames already on the stack.

    Needed because the recursion-limit test has to choose a limit *relative* to wherever
    pytest happens to be, rather than an absolute number: a fixed low limit raises
    RecursionError from setrecursionlimit() itself the moment the runner's own stack is
    deeper than it, which varies with pytest version, plugins and xdist.

    Returns:
        int: frames between here and the top of the stack
    """
    depth = 0
    frame = sys._getframe()
    while frame is not None:
        depth += 1
        frame = frame.f_back
    return depth


def test_a_recursion_error_is_translated_rather_than_escaping():
    """The backstop behind the depth limit.

    MAX_NESTING_DEPTH should make this unreachable, so it is provoked directly by
    lowering the interpreter's own limit to just above the current stack - enough to keep
    running, far too little for the hundreds of frames a deep rule needs. The cost of the
    bound being one interpreter release too generous is a raw RecursionError reaching a
    control process, and the text comes from a file an MCP client can write, so a report
    about a bad rule is the right outcome even when the first line of defence has been
    out-thought.
    """
    original = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(_current_stack_depth() + 30)
    except (RecursionError, ValueError):  # pragma: no cover - environment-dependent
        pytest.skip("cannot lower the recursion limit from this stack depth")
    try:
        with pytest.raises(RuleSyntaxError, match="too deeply"):
            parse_rule("(" * (MAX_NESTING_DEPTH - 1) + "1" + ")" * (MAX_NESTING_DEPTH - 1), NAMES)
    finally:
        sys.setrecursionlimit(original)


class TestArityWording:
    """The message a caller gets when a function is given the wrong number of arguments.

    The bounded-range case is not reachable through any current function - every entry in
    FUNCTION_ARITY is exact or unbounded - so it is tested directly rather than through a
    rule. It existed as a literal "..." placeholder until review found it, which is how a
    message stays broken until the day someone adds the function that needs it.
    """

    @pytest.mark.parametrize(
        "minimum,maximum,expected",
        [
            (1, 1, "1 argument"),
            (3, 3, "3 arguments"),
            (2, None, "2 or more arguments"),
            (1, 3, "1 to 3 arguments"),
        ],
    )
    def test_each_shape_reads_naturally(self, minimum, maximum, expected):
        assert _arity_phrase(minimum, maximum) == expected

    def test_no_shape_produces_a_placeholder(self):
        for minimum, maximum in [(1, 1), (2, None), (1, 3), (0, 5)]:
            assert "..." not in _arity_phrase(minimum, maximum)

    def test_the_real_message_uses_it(self):
        with pytest.raises(RuleSyntaxError, match="abs\\(\\) takes 1 argument, got 2"):
            parse_rule("abs(1, 2)", NAMES)


class TestMalformedNumbers:
    """A number pattern matches greedily but can stop short.

    `1e` yields the digit and leaves the `e` to be read as a name, so the rule parsed on
    and the operator was told about a stray identifier rather than the broken literal
    they actually typed. Anything running straight on from a number is that mistake.
    """

    @pytest.mark.parametrize("text", ["1e", "2x", "1e+", "3abc", "1_000"])
    def test_a_number_running_into_a_name_is_named_as_the_problem(self, text):
        with pytest.raises(RuleSyntaxError) as exc:
            parse_rule(text, NAMES)
        message = str(exc.value)
        assert "not a valid number" in message
        assert "offset 0" in message

    def test_the_message_shows_the_whole_offending_run_not_just_the_digits(self):
        # "1e" is the useful thing to show. Reporting only "1" would describe the half
        # that was fine.
        with pytest.raises(RuleSyntaxError, match="'1e'"):
            parse_rule("1e", NAMES)

    @pytest.mark.parametrize("text", ["1e3", "1e-3", "1E3", "1.5", "1 and 2", "1 + 2", "min(1, 2)"])
    def test_well_formed_numbers_are_unaffected(self, text):
        parse_rule(text, NAMES)

    def test_a_keyword_jammed_against_a_number_is_now_refused(self):
        # Deliberate consequence rather than an oversight: `1and 2` used to parse, because
        # the tokeniser happily produced number, name, number. Requiring the space is
        # worth losing that - nobody writes it on purpose, and accepting it means `1e`
        # cannot be diagnosed.
        with pytest.raises(RuleSyntaxError, match="not a valid number"):
            parse_rule("1and 2", NAMES)
        assert parse_rule("1 and 2", NAMES).evaluate({}) == 1.0


class TestNanIsNotSwallowedByAComparison:
    """`min`, `max` and `clamp` compare, and every comparison against nan is False.

    So `max(18.0, nan)` was 18.0 and `clamp(nan, 0, 100)` was 0.0: a garbage reading came out
    of the shipped example's own `max(target, dew + 5)` as a plausible setpoint, and the
    controller's finite check - documented as the last line of defence - had nothing left to
    catch. `min` happened to propagate where `max` did not, so the same reading gave
    different answers depending on the order the operator wrote the arguments in.
    """

    NAN = float("nan")

    @pytest.mark.parametrize(
        "expression, bindings",
        [
            pytest.param("max(target, dew + 5)", {"target": 18.0, "dew": NAN}, id="the-shipped-example"),
            pytest.param("max(a, b)", {"a": NAN, "b": 3.0}, id="max-nan-first"),
            pytest.param("max(b, a)", {"a": NAN, "b": 3.0}, id="max-nan-second"),
            pytest.param("min(a, b)", {"a": NAN, "b": 3.0}, id="min-nan-first"),
            pytest.param("min(b, a)", {"a": NAN, "b": 3.0}, id="min-nan-second"),
            pytest.param("clamp(x, 0, 100)", {"x": NAN}, id="clamp-value"),
            pytest.param("clamp(1, x, 100)", {"x": NAN}, id="clamp-lower-bound"),
            pytest.param("min(a, b, c)", {"a": 1.0, "b": NAN, "c": 3.0}, id="buried-in-the-middle"),
        ],
    )
    def test_it_comes_out_the_other_side(self, expression, bindings):
        result = parse_rule(expression, sorted(bindings)).evaluate(bindings)
        assert math.isnan(result), f"{expression} turned a nan into {result!r}"

    @pytest.mark.parametrize(
        "expression, bindings, expected",
        [
            pytest.param("max(a, b)", {"a": 1.0, "b": 2.0}, 2.0, id="max"),
            pytest.param("min(a, b)", {"a": 1.0, "b": 2.0}, 1.0, id="min"),
            pytest.param("clamp(a, 0, 10)", {"a": 50.0}, 10.0, id="clamp-high"),
            pytest.param("clamp(a, 0, 10)", {"a": -5.0}, 0.0, id="clamp-low"),
        ],
    )
    def test_ordinary_values_are_untouched(self, expression, bindings, expected):
        assert parse_rule(expression, sorted(bindings)).evaluate(bindings) == expected

    def test_an_infinity_is_not_a_nan_and_still_compares(self):
        """Infinity orders properly, so these functions have a correct answer for it and
        should give it. It is the controller's finite check that refuses it later."""
        result = parse_rule("min(a, b)", ["a", "b"]).evaluate({"a": float("inf"), "b": 3.0})
        assert result == 3.0


def _random_rule(chooser, depth=0):
    """Return the text of a random rule over ``a``, ``b`` and ``divisor``, every construct the
    language has, nested to at most four levels."""
    if depth >= 4 or chooser.random() < 0.25:
        return chooser.choice(["a", "b", "divisor", "0", "1", "2.5", "100"])
    kind = chooser.randrange(8)
    left, right = _random_rule(chooser, depth + 1), _random_rule(chooser, depth + 1)
    if kind == 0:
        return f"({left} {chooser.choice(['+', '-', '*', '/'])} {right})"
    if kind == 1:
        return f"({left} {chooser.choice(['<', '<=', '>', '>=', '==', '!='])} {right})"
    if kind == 2:
        return f"({left} {chooser.choice(['and', 'or'])} {right})"
    if kind == 3:
        return f"(not {left})"
    if kind == 4:
        return f"(-{left})"
    if kind == 5:
        return f"{chooser.choice(['min', 'max'])}({left}, {right})"
    if kind == 6:
        return f"if({left}, {right}, {_random_rule(chooser, depth + 1)})"
    return chooser.choice([f"abs({left})", f"clamp({left}, {right}, {_random_rule(chooser, depth + 1)})"])


def _outcome(function, *args):
    """Return what a call gave, or the error it raised as its type and message."""
    try:
        value = function(*args)
    except RuleEvaluationError as exc:
        return ("error", str(exc))
    return ("nan",) if math.isnan(value) else ("value", value)


class TestABoundRule:
    """``Rule.bind``, which a planner uses to evaluate one rule at many readings under the same
    inputs: every part not reading the free name is worked out once. It must give what the
    rule gives, value or error, for every value of the free name."""

    def test_it_gives_what_the_rule_gives_for_every_rule_binding_and_value(self):
        """Random rules over every construct, against bindings that divide by zero, read a
        nan, a bool or a string, leave a name out or bind the free one too, at values that do
        the same."""
        import random

        chooser = random.Random(20261209)
        bindings_tried = [
            {"b": 2.0, "divisor": 0.0},
            {"b": -1.5, "divisor": 3.0},
            {"b": math.nan, "divisor": 1.0},
            {"b": True, "divisor": 2.0},
            {"b": "high", "divisor": 2.0},
            {"divisor": 2.0},
            # The free name bound too, as a planner's step bindings hold the reading now: the
            # value it is evaluated at must win wherever the rule reads it.
            {"a": 3.0, "b": 2.0, "divisor": 1.0},
        ]
        compared = 0
        for _ in range(400):
            rule = parse_rule(_random_rule(chooser), allowed_names={"a", "b", "divisor"})
            for bindings in bindings_tried:
                bound = rule.bind(bindings, "a")
                for value in (0.0, 1.0, -2.0, 7.5, math.nan):
                    expected = _outcome(rule.evaluate, {**bindings, "a": value})
                    assert _outcome(bound.evaluate, value) == expected, (rule.source, bindings, value)
                    compared += 1
        assert compared == 400 * 7 * 5

    def test_what_does_not_read_the_free_name_is_worked_out_once(self):
        """The dew-point margin: everything but the room's reading is one number."""
        rule = parse_rule(
            "max(dew + (low + (high - low) * (1 - cloud/100)) - inside, 0) * 10",
            allowed_names={"dew", "low", "high", "cloud", "inside"},
        )
        bound = rule.bind({"dew": 9.7, "low": 1.0, "high": 3.0, "cloud": 36.0, "inside": 99.0}, "inside")
        assert bound.bindings is None
        assert bound.evaluate(11.0) == pytest.approx(9.8)
        assert bound.evaluate(13.0) == 0.0

    def test_a_part_that_fails_is_kept_to_fail_only_where_the_rule_reaches_it(self):
        """A division by zero in the branch ``if`` takes only below 5: above it the rule has a
        value, below it the same error the rule unbound gives."""
        rule = parse_rule("if(a < 5, total / divisor, a)", allowed_names=NAMES)
        bound = rule.bind({"total": 1.0, "divisor": 0.0}, "a")
        assert bound.evaluate(6.0) == 6.0
        with pytest.raises(RuleEvaluationError, match="division by zero"):
            bound.evaluate(4.0)

    def test_a_rule_not_reading_the_free_name_is_one_value(self):
        bound = parse_rule("dew + 3", allowed_names=NAMES).bind({"dew": 9.0}, "target")
        assert bound.evaluate(1.0) == bound.evaluate(50.0) == 12.0
