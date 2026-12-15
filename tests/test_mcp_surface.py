"""Guards on the MCP server's *advertised surface* - the titles and descriptions a
client loads on every session and a model reads to choose a tool.

The mechanical half of the AI-consumer standard was already enforced per module:
``tests/test_mcp_read.py`` and ``tests/test_mcp_write.py`` fail on a tool with no
title or no safety hint. This module covers the half that had no guard - the prose,
and the size of the surface as a whole - and it spans read tools, write tools,
prompts and resources, so it lives in its own module rather than in any one of
theirs.

What is checked, and why each is a guard rather than a preference:

* Every tool, prompt and resource carries a description, and a title distinct from
  its name. Both fields are optional in the MCP schema - verified against revision
  2026-07-28 of the specification, whose Tool/Prompt/Resource data types make them
  so - and nothing but a test therefore stops a new registration shipping without
  them, which is exactly how the resources shipped from 5.0 to 5.3 advertising a
  URI, a name and nothing else.
* Every tool description names the sibling tools a caller might otherwise reach
  for, from the ``SIBLINGS`` table below. The table must list every registered tool,
  so a *new* tool fails this module until someone has decided which of its
  neighbours it must be told apart from. That decision is the point; the assertion
  only makes it unskippable.
* No description names a tool that does not exist. A rename otherwise leaves a
  stale pointer that reads as authoritative and sends the model to a tool it cannot
  call.
* Every tool description says something about how it fails. A model recovers from a
  refusal it was warned about and cannot from one it was not, and the annotation
  fields carry none of this - the specification tells clients to treat annotations
  as untrusted hints, so prose is the only place it can live.
* The total size stays within a recorded budget. Every byte here is paid for on
  every session that loads the surface, so growth is a deliberate act with a reason
  in the commit message, not a drift nobody measured.

The recorded budget is the constants below rather than a figure repeated here: a
measurement written into prose is a second copy of a number the assertions already
hold, and only the assertions are what CI reads. ``architecture/mcp-server.md``
carries the reasoning for the surface's shape and the history of how it grew.
"""

from mcp.server.mcpserver import MCPServer

import anyio
import pytest

from johomu.mcp_common import TRANSLATES_FAILURES
from johomu.mcp_collectors import register_collector_tools
from johomu.mcp_controls import register_control_tools
from johomu.mcp_dashboards import register_dashboard_tools
from johomu.mcp_prompts import register_prompts
from johomu.mcp_read import register_read_tools
from johomu.mcp_resources import register_resources
from johomu.mcp_write import register_write_tools

# Which siblings each tool must name, so a caller can tell why to pick it rather than
# them. Nearest neighbour, not every tool: naming every tool in every description would
# pay for the whole surface once per tool and discriminate nothing.
SIBLINGS = {
    "list_sources": {"list_fields", "query_history", "get_current_state", "get_documentation"},
    "list_fields": {"list_sources", "query_history", "get_documentation"},
    # The dashboard tool's neighbours are the two a caller would otherwise reach for:
    # the raw schema, and running a query rather than being handed one.
    "suggest_dashboard_panels": {"list_fields", "query_history"},
    "query_history": {"list_sources", "list_fields", "get_current_state", "get_data_range"},
    # The pair a caller most often confuses: now versus recorded history.
    "get_current_state": {"query_history", "get_data_range", "list_sources"},
    "get_data_range": {"query_history", "get_current_state", "list_fields", "list_sources"},
    "get_documentation": {"list_fields", "list_sources"},
    # The log is where a collector or control says what went wrong; the two it is confused with
    # are what a control has worked out, and what a collector recorded.
    "read_logs": {"get_control_state", "query_history"},
    # The question that raised this work: nothing in this description ruled out the reading
    # that it lists devices for every collector, because it never named the tool that
    # actually does that.
    "hue_list_devices": {"hue_set_light", "get_current_state"},
    "hue_set_light": {"hue_list_devices", "get_current_state", "query_history"},
    "speedtest_run": {"get_current_state", "query_history", "get_data_range"},
    # The control pair's confusable neighbour is not each other, it is "what is the
    # device doing now": a control describes what *should* happen, and a caller asked
    # whether the heating is on wants the device rather than the loop.
    "list_controls": {"get_control", "get_current_state"},
    "get_control": {"list_controls", "get_current_state", "get_control_state"},
    # The pair this one is confused with is `get_control`, which returns what the control was
    # told to do where this returns what it has since worked out - and `list_controls`, which
    # says whether it is running at all.
    "get_control_state": {"get_control", "list_controls"},
    # The two it is confused with: the loop's own history, and what the device is doing now.
    "get_control_devices": {"get_control_state", "query_history", "get_current_state"},
    # Read from the same history as both of these, which return it raw where this fits it.
    "fit_control_model": {"query_history", "get_control_devices"},
    # A write tool's confusable neighbours are the other ways to change the same control.
    # The narrow one is named from the broad one deliberately: rewriting a whole document
    # to switch a control off is how a misremembered stage ladder reaches the heaters.
    "save_control": {"get_control_schema", "get_control", "set_control_enabled"},
    "set_control_enabled": {"save_control", "list_controls"},
    "delete_control": {"set_control_enabled", "get_control"},
    # The format, not the contents. Its neighbours are the two tools that return a
    # real document, because a caller wanting "show me the conservatory control" will
    # otherwise land here and get a description of the shape instead.
    "get_control_schema": {"list_controls", "get_control"},
    # The collector settings are confused with the data the collectors gather, and the update
    # tool with nothing else: the read tool is what it patches and what says it may.
    "get_collector_settings": {"update_collector_settings", "get_current_state"},
    "update_collector_settings": {"get_collector_settings"},
}

# Backticked identifiers that are payload keys, parameters or settings - not tools. The
# stale-reference check below flags any other underscored token, so a genuinely new key
# lands here and a renamed tool lands as a failure.
NON_TOOL_IDENTIFIERS = {
    # Keys in `get_control_state`'s own result rather than tools.
    "matches_document",
    "held_by_minimum",
    "model_bias",
    "per_hour",
    "started_from",
    "min_transition_seconds",
    # Keys in the collector-settings results, not tools.
    "in_effect",
    "as_of",
    # Keys in save_control's result, not tools.
    "device_plan",
    "brightness_pct",
    "group_by",
    "color_temp_k",
    "duration_seconds",
    "instance_tag",
    "limit_per_instance",
    "points_present",
    "retention.known",
    "span_seconds",
    "tag_keys",
    "panel_type",
    "value_mappings",
    "avoid_aggregations",
    # The fitted model's parameter names and the fit's own arguments and result keys.
    "model_self",
    "extra_inputs",
}

# Words that describe how a call fails. A description mentioning none of them is
# silent about its failure behaviour. Stems, so "fails"/"failure"/"failing" all count -
# the guard is that failure is addressed at all, not that it is worded one way.
FAILURE_WORDS = ("error", "reject", "refus", "fail", "unreachable")

# How a read tool states its side effects in prose. read_only_hint says the same thing
# in a field clients are told to distrust, so the description carries it as well. One
# phrase rather than a list of accepted wordings: the surface reads as one voice, and a
# guard that accepts any of six phrasings stops guarding anything.
READ_ONLY_PHRASE = "changes nothing"

# What each writing tool must say it does, since "read_only_hint is False" is a field a
# client may distrust and says nothing about *what* changes. Declared per tool rather
# than matched against a list of hopeful keywords: an earlier version of this guard
# accepted the substring "run", which "truncated" satisfies, so it passed on
# descriptions that said nothing at all. A new write tool fails until its own phrase is
# named here.
WRITE_EFFECT_PHRASES = {
    "hue_set_light": "changes a real device",
    "speedtest_run": "saturates the connection",
    # These three do not touch a device themselves; they change the rules a control process
    # then actuates from, which is a larger thing and has to read as one.
    "save_control": "actuates devices",
    "set_control_enabled": "makes its devices safe",
    "delete_control": "makes its devices safe",
    "update_collector_settings": "restarts the collectors",
}

# Recorded ceilings, not predictions - see the table in this module's docstring for
# what is actually measured. Raising one is a deliberate decision that belongs in the
# commit message with its reason.
# Raised from 13,550 when the two read-only control tools were added: 1,951 bytes for
# `list_controls` and `get_control` together, a little over the per-tool average the
# surface already carries. Two things are bought with it, both of which stop a caller
# drawing a wrong conclusion rather than merely informing it. The three-valued `running`
# paragraph: without it, "nothing is supervising" reads as "the control is stopped" and a
# caller goes looking for a crash that never happened. And the `readable`/`valid` pair:
# a control listed with neither would look like one that simply has no devices.
# Raised again, 15,500 -> 16,500, for `get_control_schema` at 1,034 bytes - the smallest of
# the three control tools and the one that pays for itself most directly. Without it a client
# composing a control guesses at the format, and the store refuses an invalid document rather
# than repairing it, so each guess is a round trip. The description is what tells a model the
# tool exists at all; the format it returns costs nothing until it is called.
# **Raised from 16,500 when the fixture stopped under-measuring.** `controls.mcp_write` was
# not set, so `save_control`, `set_control_enabled` and `delete_control` registered nowhere
# here and their descriptions were never counted, while any install with writes on advertised
# them. The measured surface was 18,568 the moment they were included - the ceiling had not
# been holding what it claimed. Kept deliberately tight rather than rounded up, because the
# point of the number is that the next tool is a decision somebody takes on purpose.
# The three write descriptions then grew by about 250 bytes to satisfy the prose guards they
# had never been held to: each now states how it fails, what it changes in the words
# WRITE_EFFECT_PHRASES records, and names its confusable neighbours. `save_control` gained
# the round-trip instruction - read with `get_control`, change the key, send it back - which
# is the mitigation for a whole-document tool and was worth the bytes on its own.
# **Raised from 18,900 for `get_control_state`**, which is the decision this number exists to
# force. It earns its bytes: a control's integral is the one thing that explains an output
# moving against its input, and nothing else advertised here can show it - the alternative on
# a real install was inferring the loop's internals from device output, which produced three
# plausible hypotheses and no answer. Two thirds of the rise is the tool itself; the rest is
# `get_control` naming it back, which the discrimination guard requires and is right to: the
# two are precisely the pair a caller would otherwise confuse, one holding what the control
# was told and the other what it has since learned.
# Raised again, 19,900 -> 20,000 (and the total 22,100 -> 22,200), for one sentence in
# `get_control_state` pointing at `query_history` for a control's recorded cycles. The
# controls' history is not a collected source, so without it nothing a caller reads leads
# there: the record would exist and a model tuning the gains would never find it.
# **Raised 20,000 -> 20,850 (and the total 22,200 -> 23,050) for `get_control_devices`**, at
# 838 bytes. Tuning a control's ladder - which heater does the work, whether one switches too
# often, whether a minimum keeps holding one - needs per-device figures that neither the loop's
# history nor any collector has: the collectors see what a device ended up doing, not what the
# control decided or held. The description names the tool's two confusable neighbours, the
# loop's history and the device's present state, because those are what a caller would reach
# for instead.
# **And the total raised again, 23,050 -> 23,700, because the fixture was under-measuring.**
# `controls.db` was not set, so the controls history's two resources, `schema://controls` and
# `state://controls`, were not registered here while every install recording its controls
# advertised them. Setting it, which `get_control_devices` now needs to register at all, added
# their 633 bytes, already being sent - the ceiling had not been holding what it claimed, as
# with the write tools above.
# Raised 20,850 -> 20,950 (total 23,700 -> 23,800) for what `held` means in the device summary,
# and for the controls source naming `get_control_devices`. "Held" reads as "kept still", and
# the summary means "not allowed to change" - the difference is the case where no rung could
# keep a device still and it moved anyway, which is the thing worth finding. The pointer is
# for an agent reading the controls history, which otherwise never learns the summary exists.
# A deliberate choice of less friction for the tuning agent over the bytes.
# **Raised 20,950 -> 22,200 (total 23,800 -> 25,100) for `fit_control_model`.** A model of the
# plant cannot be read off any other tool: the history tools return the raw cycles, and turning
# those into coefficients a planner can use, with an error measured on data the fit never saw,
# is arithmetic a client would otherwise do by hand in context, without the held-out check. The
# description carries the model's formula because the returned parameters mean nothing without
# it; what the result keys mean is in CONTROLS.md.
# `schema://controls_plan` is counted in the total: recorded data the read tools could not see
# left an agent tuning a plan blind to what it intended. It has a schema resource and no state
# resource, because its newest points are in the future.
# **Raised 22,200 -> 23,250 (total 25,500 -> 26,500) for `read_logs`**, at 1,027 bytes. The log
# is where this service deliberately reports what it does not store - a control input falling
# back to its fallback, a source that keeps failing, a forecast field refused - and no other
# tool reaches it, so a client diagnosing a control had the operator paste the journal across.
# Most of the bytes are the parameter list and the `oldest`/`truncated` pair, without which a
# caller reads "no entries" as "nothing happened" rather than "the log does not reach back".
# **Raised 23,250 -> 24,400 (total 26,500 -> 27,700) for the two collector-settings tools**, at
# 1,157 bytes together.  Without them, changing an interval meant the operator editing a file
# and restarting the service; the read tool is also what tells a caller which settings are fixed,
# and the update tool's refusal list is what stops a model trying a credential or a host.
MAX_TOOL_BYTES = 24_400
MAX_SINGLE_TOOL_BYTES = 2_100
MAX_PROMPT_BYTES = 600
MAX_BYTES_PER_RESOURCE = 400
MAX_TOTAL_BYTES = 27_700

SETTINGS = {
    "sources": ["hue", "speedtest"],
    "influx": {"url": "http://influx.example", "user": "u", "password": "p"},
    "hue": {"host": "hue.example", "user": "abc", "db": "hue_db", "mcp_read_write": True},
    "speedtest": {"db": "speedtest_db", "mcp_read_write": True},
    # Both on, because this module measures the whole advertised surface and a capability
    # switched off is absent from it. With controls off the control tools would not register
    # and every guard below would pass by not looking at them - which is what happened to
    # the three write tools: `enabled` was set and `mcp_write` was not, so `save_control`,
    # `set_control_enabled` and `delete_control` were advertised to any install that
    # switched writes on and measured by nothing here. A guard that stops looking is worse
    # than no guard, because it reports success either way.
    # `db` too, or `get_control_devices` is not registered and goes unmeasured.
    "controls": {"enabled": True, "mcp_write": True, "db": "controls"},
    # On for the same reason, or `update_collector_settings` goes unmeasured.
    "collectors": {"mcp_write": True},
}


def _server():
    """Build the whole advertised surface: every read tool, both write-enabled
    sources' tools, every prompt, and the per-source resources.

    Needs no mocking - registration reads settings and class metadata only, and
    ``enabled_sources`` is passed so the write/prompt gate does not construct
    handlers to decide, and ``controls.enabled`` is set in SETTINGS so the control
    tools register - registration reads no control document, so no store is needed.
    """
    server = MCPServer(name="surface")
    register_read_tools(server, SETTINGS, None)
    register_dashboard_tools(server, SETTINGS, None)
    register_write_tools(server, SETTINGS, None, enabled_sources=["hue", "speedtest"])
    register_prompts(server, SETTINGS, None, enabled_sources=["hue", "speedtest"])
    register_resources(server, SETTINGS, None)
    register_control_tools(server, SETTINGS, None)
    register_collector_tools(server, SETTINGS, None)
    return server


def _blen(text):
    """Size of one advertised string in bytes, which is what the context costs."""
    return len((text or "").encode("utf-8"))


def _prose(text):
    """One description as a single whitespace-normalised line.

    Every prose check below matches substrings, and a docstring keeps the newlines it
    was wrapped with - so "changes nothing" split across a line break would fail a
    guard that the description actually satisfies. Line wrapping is incidental to what
    was written, so it is normalised away before matching rather than worked around in
    each assertion.
    """
    return " ".join((text or "").split())


@pytest.fixture(scope="module")
def surface():
    """The three advertised lists, built once."""
    server = _server()
    return {
        "tools": anyio.run(server.list_tools),
        "prompts": anyio.run(server.list_prompts),
        "resources": anyio.run(server.list_resources),
    }


@pytest.fixture(scope="module")
def registered():
    """The server itself, for the checks that need the registered callables.

    The ``surface`` fixture holds what a client is *told*; this holds what would
    actually run, which is where the failure-translation guard has to look.
    """
    return _server()


class TestEverythingAdvertisedIsDescribed:
    def test_the_fixture_registers_the_whole_surface(self, surface):
        # Nothing below can pass vacuously: if a registration is dropped or the
        # fixture stops enabling writes, this fails first and names what is missing.
        assert {tool.name for tool in surface["tools"]} == set(SIBLINGS)
        assert {prompt.name for prompt in surface["prompts"]} == {
            "home_status",
            "usage_trends",
            "control_device",
        }
        assert {str(resource.uri) for resource in surface["resources"]} == {
            "docs://reference",
            "schema://controls",
            "schema://controls_plan",
            "schema://hue",
            "schema://speedtest",
            "state://controls",
            "state://hue",
            "state://speedtest",
        }

    @pytest.mark.parametrize("kind", ["tools", "prompts", "resources"])
    def test_every_registration_has_a_description(self, surface, kind):
        for item in surface[kind]:
            label = getattr(item, "name", None) or str(item.uri)
            assert item.description, f"{kind[:-1]} {label} has no description"

    @pytest.mark.parametrize("kind", ["tools", "prompts", "resources"])
    def test_every_registration_has_a_title_distinct_from_its_name(self, surface, kind):
        for item in surface[kind]:
            label = getattr(item, "name", None) or str(item.uri)
            assert item.title, f"{kind[:-1]} {label} has no title"
            assert item.title != item.name, f"{kind[:-1]} {label}'s title repeats its name"

    def test_each_resource_says_which_tool_covers_the_same_data(self, surface):
        # The design rule is that anything exposed as a resource is also a tool. A
        # client choosing between them can only know that if the resource says so.
        covering = {
            "docs://reference": "get_documentation",
            "schema://controls": "list_fields",
            "schema://controls_plan": "list_fields",
            "schema://hue": "list_fields",
            "schema://speedtest": "list_fields",
            "state://controls": "get_current_state",
            "state://hue": "get_current_state",
            "state://speedtest": "get_current_state",
        }
        for resource in surface["resources"]:
            tool = covering[str(resource.uri)]
            assert tool in _prose(resource.description), f"{resource.uri} does not name its tool `{tool}`"


class TestToolDescriptionsDiscriminate:
    def test_every_tool_names_its_declared_siblings(self, surface):
        for tool in surface["tools"]:
            for sibling in sorted(SIBLINGS[tool.name]):
                assert f"`{sibling}`" in _prose(tool.description), (
                    f"{tool.name} does not name its sibling `{sibling}` - a caller cannot tell "
                    f"why to pick one rather than the other"
                )

    def test_no_tool_names_a_tool_that_does_not_exist(self, surface):
        import re

        registered = {tool.name for tool in surface["tools"]}
        for tool in surface["tools"]:
            for token in re.findall(r"`([A-Za-z][\w.]*_[\w.]*)`", _prose(tool.description)):
                assert token in registered or token in NON_TOOL_IDENTIFIERS, (
                    f"{tool.name} names `{token}`, which is not a registered tool. Fix the "
                    f"reference, or add it to NON_TOOL_IDENTIFIERS if it is a key or setting"
                )

    def test_every_tool_states_how_it_fails(self, surface):
        for tool in surface["tools"]:
            lowered = _prose(tool.description).lower()
            assert any(word in lowered for word in FAILURE_WORDS), (
                f"{tool.name} says nothing about how it fails; the annotation fields cannot "
                f"carry that and clients are told to treat them as untrusted anyway"
            )

    def test_every_tool_says_whether_it_changes_anything(self, surface):
        # Side effects in prose, per the standard: read_only_hint is a hint a client
        # may distrust, so the description carries it too. A read tool says it changes
        # nothing; a write tool says what it changes.
        for tool in surface["tools"]:
            lowered = _prose(tool.description).lower()
            if tool.annotations.read_only_hint:
                assert READ_ONLY_PHRASE in lowered, (
                    f"{tool.name} is read-only but does not say so in prose (expected {READ_ONLY_PHRASE!r})"
                )
            else:
                phrase = WRITE_EFFECT_PHRASES.get(tool.name)
                assert phrase, (
                    f"{tool.name} writes but WRITE_EFFECT_PHRASES does not say what it changes - decide, then assert it"
                )
                assert phrase in lowered, (
                    f"{tool.name} writes but its description does not say so (expected {phrase!r})"
                )


class TestTheSurfaceIsVersionIndependent:
    """The same bytes on every supported Python, and nothing bypassing the registrar.

    CPython 3.13 strips a docstring's leading indentation at compile time and 3.11-3.12
    do not, while the SDK advertises ``fn.__doc__`` verbatim - so before
    ``register_tool()`` existed, the older half of the supported range shipped every
    continuation line with eight leading spaces on it, 1,272 bytes of whitespace across
    the surface, invisible to anyone developing on 3.13+. The budget test below found it
    on its first CI run; these two keep it found.
    """

    def test_every_advertised_description_is_already_normalised(self, surface):
        # cleandoc is idempotent, so a correctly registered description equals its own
        # cleandoc - and an un-dedented one does not, because a common margin is exactly
        # what cleandoc removes. Real on 3.11-3.12, trivially true on 3.13+.
        #
        # Deliberately not "no line starts with whitespace": the bullet lists in
        # query_history and get_data_range wrap with a two-space hanging indent, which is
        # meaningful structure in the text rather than an artefact of the source. An
        # earlier version of this assertion banned all leading whitespace and failed on
        # exactly those, which would have meant flattening readable prose to satisfy a
        # guard that had the wrong rule.
        import inspect

        for kind in ("tools", "prompts", "resources"):
            for item in surface[kind]:
                label = getattr(item, "name", None) or str(item.uri)
                description = item.description or ""
                assert description == inspect.cleandoc(description), (
                    f"{kind[:-1]} {label} advertises an un-normalised description "
                    f"({len(description.encode())} bytes, "
                    f"{len(inspect.cleandoc(description).encode())} once dedented) - "
                    f"register through register_tool() so every supported Python "
                    f"advertises the same bytes"
                )

    def test_nothing_registers_a_tool_around_the_registrar(self):
        """No module reaches past `register_tool()` to `@server.tool` directly.

        The effect test above cannot catch a bypass on 3.13+, where the compiler hides it, so
        the source is checked - the one guard that fails on every version, including the
        machine the mistake is made on.

        **Every `mcp_*` module, discovered rather than listed.** It named `mcp_read` and
        `mcp_write` while four modules registered tools, so `mcp_dashboards` and
        `mcp_controls` could have bypassed the registrar and this would have passed. A
        hand-maintained list of the modules to check is a list somebody forgets to extend,
        which is the same failure as the bypass it is guarding against.
        """
        import pathlib

        root = pathlib.Path(__file__).resolve().parent.parent
        modules = sorted((root / "johomu").glob("mcp*.py"))
        assert modules, "no MCP modules were found to check, so this guard is not guarding"
        for module in modules:
            text = module.read_text(encoding="utf-8")
            assert "@server.tool(" not in text, (
                f"{module.name} registers a tool directly with @server.tool - use "
                f"@register_tool(server, ...) so the docstring is dedented first"
            )


class TestSurfaceBudget:
    """The total is tracked as a metric, so an addition is judged against a figure."""

    def test_no_description_advertises_leaked_source_indentation(self, surface):
        """A description must not carry its docstring's own indentation.

        `register_tool()` runs `cleandoc`, which strips the indent *common* to every line
        after the first - so a docstring whose paragraphs are indented inconsistently has
        only the smallest prefix removed, and the rest is advertised as leading
        whitespace. That is the same waste `register_tool` exists to prevent, arriving by
        a different route, and neither the byte budget nor the prose guards notice it: it
        looks like ordinary bytes.

        Found in `suggest_dashboard_panels`, which advertised 112 bytes of it from the
        commit that added it - its body was at 16 spaces and one later-edited paragraph at
        8, so `cleandoc` removed 8 and left 8 on fourteen lines.

        Two spaces is deliberate continuation - `query_history` indents its parameter list
        that way - so the threshold is four, which no hand-written continuation uses.
        """
        offenders = []
        for kind in ("tools", "prompts", "resources"):
            for item in surface[kind]:
                for line in (item.description or "").splitlines():
                    if line.strip() and (len(line) - len(line.lstrip())) >= 4:
                        offenders.append(f"{getattr(item, 'name', item)}: {line[:60]!r}")
        assert not offenders, "advertised description(s) carrying leaked indentation: " + "; ".join(offenders)

    def test_tool_descriptions_stay_within_budget(self, surface):
        sizes = {tool.name: _blen(tool.description) for tool in surface["tools"]}
        total = sum(sizes.values())
        biggest, biggest_size = max(sizes.items(), key=lambda item: item[1])
        assert biggest_size <= MAX_SINGLE_TOOL_BYTES, (
            f"`{biggest}` is {biggest_size} bytes, over the {MAX_SINGLE_TOOL_BYTES}-byte per-tool ceiling"
        )
        assert total <= MAX_TOOL_BYTES, (
            f"tool descriptions total {total} bytes, over the {MAX_TOOL_BYTES}-byte budget: {sizes}"
        )

    def test_prompt_descriptions_stay_within_budget(self, surface):
        total = sum(_blen(prompt.description) for prompt in surface["prompts"])
        assert total <= MAX_PROMPT_BYTES, f"prompt descriptions total {total} bytes"

    def test_resource_descriptions_stay_within_budget(self, surface):
        # Per resource, not in total: the count grows with the number of configured
        # sources, so a total would fail on an install with more of them rather than
        # on a description that grew.
        for resource in surface["resources"]:
            size = _blen(resource.description)
            assert size <= MAX_BYTES_PER_RESOURCE, f"{resource.uri} is {size} bytes"

    def test_the_whole_surface_stays_within_budget(self, surface):
        total = sum(_blen(item.description) for kind in ("tools", "prompts", "resources") for item in surface[kind])
        assert total <= MAX_TOTAL_BYTES, (
            f"the advertised description surface totals {total} bytes, over the "
            f"{MAX_TOTAL_BYTES}-byte budget - raising it is a deliberate decision that "
            f"belongs in the commit message with its reason"
        )


class TestEveryAdvertisedThingExplainsItsFailures:
    """The guard for the hole that let a whole half of the surface go unchecked.

    The tool half of this was caught by CI, but only because two tests in
    test_mcp_read.py happened to assert on an error message. The resource half was
    caught by nothing: test_mcp_resources.py covered three happy-path reads and no
    failure at all, so `state://hue` answering "Error reading resource state://hue" to
    an unreachable InfluxDB, an unusable source and a genuine bug alike was invisible
    to the entire suite. It was found by reading the SDK, which is not a process.

    Per-item tests could not have closed that: they cover what someone remembered to
    write one for, which is exactly what went missing. So this asks the built server
    instead. Every tool and every resource it advertises must carry a wrapper from
    `translate_failures()`, whichever module registered it and whenever it was added -
    including a module that does not exist yet, which is the case the source greps in
    the two registrar modules cannot reach.
    """

    def test_every_registered_tool_translates_anticipated_failures(self, registered):
        unwrapped = sorted(
            tool.name
            for tool in registered._tool_manager.list_tools()
            if not getattr(tool.fn, TRANSLATES_FAILURES, False)
        )
        assert not unwrapped, (
            f"tools {unwrapped} do not translate ToolParamError/SourceConnectionError - register "
            f"through register_tool() so a caller mistake reaches the model with its message "
            f"instead of a bare 'Error executing tool <name>'"
        )

    def test_every_registered_resource_translates_anticipated_failures(self, registered):
        # Templates as well as static resources. `list_resources()` returns only `_resources`;
        # a templated URI (`state://{source}`, the alternative this module's docstring records
        # considering) lands in the separate `_templates` dict, so reading one list alone would leave
        # a whole registration kind unchecked while still reporting "no bad entries found".
        registry = registered._resource_manager
        entries = [(str(r.uri), getattr(r, "fn", None)) for r in registry.list_resources()]
        entries += [(t.uri_template, getattr(t, "fn", None)) for t in registry.list_templates()]
        unwrapped = sorted(uri for uri, fn in entries if not getattr(fn, TRANSLATES_FAILURES, False))
        assert not unwrapped, (
            f"resources {unwrapped} do not translate JohomuError - register through "
            f"_register_resource() so a failed read says why instead of a bare "
            f"'Error reading resource <uri>'"
        )

    def test_the_guard_is_actually_reading_the_surface(self, registered):
        """A guard that silently enumerated nothing would pass forever.

        Both assertions above are "no bad entries found", which an empty list satisfies -
        so if a future SDK renames `_tool_manager`, stops holding the callable on `.fn`,
        or registers through some other path, they would go green while checking nothing
        at all. This fails instead, which is the difference between a check that skipped
        and a check that passed.
        """
        tools = registered._tool_manager.list_tools()
        resources = registered._resource_manager.list_resources()
        templates = registered._resource_manager.list_templates()
        assert {tool.name for tool in tools} == set(SIBLINGS), "not every tool reached the tool manager"
        assert len(resources) == 8, f"enumerated {len(resources)} resources, expected the fixture's 8"
        # No templated URIs today. Asserted rather than assumed: the moment one is added, this fails
        # and points at the guard above, which has to keep covering both kinds.
        assert not templates, f"a resource template appeared ({[t.uri_template for t in templates]}) - see above"
        assert all(callable(getattr(tool, "fn", None)) for tool in tools), "Tool.fn is no longer the callable"
        assert all(callable(getattr(resource, "fn", None)) for resource in resources), (
            "Resource.fn is no longer the callable"
        )
