"""Agent tool set management with task context awareness.

Mirrors ARTEX's pattern where:
- Per-task ToolSet filters coverage tools via DropCoverageTools
- Server-level domain tools can reintroduce tools without task context
- record_coverage requires a task context that must be preserved
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple


@dataclass
class Tool:
    """A tool with optional task context.

    Critical: if requires_task_context=True, task_context must be set
    (either explicitly or the tool will be rejected during injection).
    """
    name: str
    func: Optional[Any] = None
    task_context: Optional[Dict[str, Any]] = None
    # Tracks whether this tool inherently requires task context
    requires_task_context: bool = True


@dataclass
class ToolSet:
    """A collection of tools with task context awareness.

    Critical invariant: if a tool requires_task_context=True, it must
    always have a non-None task_context. The server-level registry must
    not reintroduce such tools without proper task context.
    """
    tools: Dict[str, Tool] = field(default_factory=dict)
    _requires_context_tools: Set[str] = field(default_factory=set)

    def add(self, name: str, func: Any = None, requires_task_context: bool = True,
            task_context: Optional[Dict[str, Any]] = None) -> None:
        """Add a tool to the set."""
        if name in self.tools:
            # Update existing
            self.tools[name].func = func
            self.tools[name].requires_task_context = requires_task_context
            if requires_task_context and task_context is not None:
                self.tools[name].task_context = task_context
            # If requires_task_context and task_context is None, keep existing task_context
            return

        # If requires_task_context but task_context is None, store as-is (None)
        # The invariant check happens during injection/listing, not here
        self.tools[name] = Tool(
            name=name,
            func=func,
            requires_task_context=requires_task_context,
            task_context=task_context,  # can be None explicitly
        )
        if requires_task_context and task_context is not None:
            self._requires_context_tools.add(name)

    def drop_coverage_tools(self) -> ToolSet:
        """Return a new ToolSet with coverage-only tools dropped.

        In ARTEX, this is tsx.DropCoverageTools(tsx.WorkerTools()).
        Coverage tools (like record_coverage) are removed from the worker's
        exec env because they require task context that workers don't have.
        """
        new_ts = ToolSet()
        for name, tool in self.tools.items():
            # Drop tools that are coverage-only and require task context
            is_coverage_tool = name in {"record_coverage", "record_fact"} and tool.requires_task_context
            if is_coverage_tool:
                continue  # drop
            new_ts.add(name, tool.func, tool.requires_task_context, tool.task_context)
        return new_ts

    def inject_domain_tools(self, other: ToolSet, company_filter: Optional[Set[str]] = None) -> None:
        """Inject tools from another ToolSet (simulating server/assembly.go domain injection).

        In ARTEX, this is the pattern:
            serverTS := agent.NewToolSet(nil, "")
            serverTS.SetAssetStore(as, as.Companies())

        The danger: domain tools are task-less by construction and can
        reintroduce coverage tools without task context, causing the
        "record_coverage requires a task context" error.

        FIX: Skip injecting any tool that requires_task_context=True
        when its task_context is None. These tools must not be reintroduced
        without proper task context.
        """
        for name, tool in other.tools.items():
            # FIX: Skip tools that require task context but have none
            if tool.requires_task_context and tool.task_context is None:
                # This is the bug scenario: re-injecting without task context
                continue

            self.add(name, tool.func, tool.requires_task_context, tool.task_context)

    def get(self, name: str) -> Optional[Tool]:
        """Get a tool by name."""
        return self.tools.get(name)

    def has(self, name: str) -> bool:
        """Check if a tool exists."""
        return name in self.tools

    def list_tools(self, filter_context: bool = True) -> List[str]:
        """List tool names, optionally filtering to only those with valid context."""
        names = list(self.tools.keys())
        if filter_context:
            # Remove tools that require task context but don't have it
            valid = []
            for name in names:
                tool = self.tools[name]
                if tool.requires_task_context and tool.task_context is None:
                    continue  # skip - would cause "requires task context" error
                valid.append(name)
            return valid
        return names

    def get_requires_context_tools(self) -> Set[str]:
        """Return names of tools that require task context."""
        return self._requires_context_tools.copy()


def test_bug_scenario_source_has_no_context():
    """Reproduce the exact bug from issue #891.

    Scenario:
    1. Worker tools have record_coverage dropped (correct)
    2. Server domain injection re-introduces record_coverage WITHOUT task context
    3. This causes the "record_coverage requires a task context" error

    The fix should prevent step 2 from happening.
    """
    # Scenario: server-level ToolSet (created with NewToolSet(nil, ""))
    # has record_coverage but WITHOUT task context (task-less by construction)
    server_ts_bug = ToolSet()
    # Explicitly add with requires_task_context=True but NO task_context
    server_ts_bug.add('record_coverage', requires_task_context=True)
    # task_context is None explicitly

    tool = server_ts_bug.get('record_coverage')
    print(f"Bug scenario - server_ts_bug record_coverage:")
    print(f"  requires_task_context: {tool.requires_task_context}")
    print(f"  task_context: {tool.task_context}")
    print(f"  task_context is None: {tool.task_context is None}")

    # Now, a task-specific tool set tries to inject from this
    task_ts = ToolSet()
    task_ts.add('scan_port', requires_task_context=False)

    # This is what happens: task_ts.inject_domain_tools(server_ts_bug)
    # Without the fix, record_coverage would be injected without context
    task_ts.inject_domain_tools(server_ts_bug)

    # After fix: record_coverage should NOT be injected without context
    has_coverage_without_context = task_ts.has("record_coverage") and \
                                   task_ts.get("record_coverage").task_context is None

    if has_coverage_without_context:
        print(f"  BUG: record_coverage injected without task context!")
        print(f"  This is the issue from #891")
        return False
    else:
        print(f"  FIX: record_coverage correctly skipped without task context")
        return True


def test_fix_skips_coverage_without_context():
    """Test that the fix correctly skips coverage tools without context."""
    # Source has record_coverage WITHOUT task context (the bug scenario)
    source_ts = ToolSet()
    source_ts.add('record_coverage', requires_task_context=True)
    # task_context is None

    # Task tool set
    task_ts = ToolSet()
    task_ts.add('scan_port', requires_task_context=False)

    # Inject - with fix, record_coverage should be skipped
    task_ts.inject_domain_tools(source_ts)

    # Verify: record_coverage should NOT be in task_ts
    assert not task_ts.has("record_coverage"), \
        "Fix: record_coverage should be skipped when source has no task_context"

    # But scan_port (no context req) should still be there
    assert task_ts.has("scan_port"), "scan_port should still inject"

    print("TEST 1 PASSED: fix skips coverage tools without context")
    return True


def test_fix_allows_coverage_with_context():
    """Test that coverage tools ARE injected when task context IS present."""
    # Source has record_coverage WITH task context
    source_ts = ToolSet()
    source_ts.add('record_coverage', requires_task_context=True,
                  task_context={"task_id": "task-123", "sandbox": "true"})

    # Task tool set
    task_ts = ToolSet()
    task_ts.add('scan_port', requires_task_context=False)

    # Inject - with fix, record_coverage should inject with context
    task_ts.inject_domain_tools(source_ts)

    # Verify: record_coverage should be in task_ts WITH context
    assert task_ts.has("record_coverage"), \
        "Fix: record_coverage should inject when task_context present"
    assert task_ts.get("record_coverage").task_context == {
        "task_id": "task-123", "sandbox": "true"
    }, "task_context should be preserved"

    print("TEST 2 PASSED: coverage tools injected when context present")
    return True


def test_fix_allows_non_coverage_without_context():
    """Test that non-coverage tools requiring context but having none are also skipped."""
    # Source has a non-coverage tool that requires task context but has none
    source_ts = ToolSet()
    source_ts.add('some_tool', requires_task_context=True)
    # task_context is None

    # Task tool set
    task_ts = ToolSet()
    task_ts.add('scan_port', requires_task_context=False)

    # Inject - with fix, some_tool should be skipped
    task_ts.inject_domain_tools(source_ts)

    # Verify: some_tool should NOT be in task_ts
    assert not task_ts.has("some_tool"), \
        "Fix: some_tool (requires context, has none) should be skipped"

    # scan_port should still be there
    assert task_ts.has("scan_port"), "scan_port should still inject"

    print("TEST 3 PASSED: non-coverage tools requiring context also skipped")
    return True


def test_fix_preserves_tools_with_context():
    """Test that tools with proper task_context are always injected."""
    # Source has tools with and without context
    source_ts = ToolSet()
    source_ts.add('tool_with_context', requires_task_context=True,
                  task_context={"task": "t1"})
    source_ts.add('tool_without_context', requires_task_context=True)
    source_ts.add('tool_no_req', requires_task_context=False)

    # Task tool set
    task_ts = ToolSet()
    task_ts.add('my_tool', requires_task_context=False)

    # Inject
    task_ts.inject_domain_tools(source_ts)

    # Verify: tool_with_context should be there with context
    assert task_ts.has("tool_with_context"), \
        "tool_with_context should inject with context"
    assert task_ts.get("tool_with_context").task_context == {"task": "t1"}, \
        "context should be preserved"

    # tool_without_context should be skipped (no context)
    assert not task_ts.has("tool_without_context"), \
        "tool_without_context should be skipped"

    # tool_no_req should inject (no context requirement)
    assert task_ts.has("tool_no_req"), "tool_no_req should inject"

    # my_tool should still be there
    assert task_ts.has("my_tool"), "my_tool should still be there"

    print("TEST 4 PASSED: fix preserves tools with context, skips without")
    return True


if __name__ == "__main__":
    print("=" * 60)
    print("ARTEX Tool Set Task Context Fix - Test Suite")
    print("=" * 60)
    print()

    # Run the bug reproduction first
    print("BUG REPRODUCTION: source has no task context")
    result0 = test_bug_scenario_source_has_no_context()
    print()

    results = []
    results.append(("TEST 1: fix skips coverage without context",
                    test_fix_skips_coverage_without_context()))
    results.append(("TEST 2: fix allows coverage with context",
                    test_fix_allows_coverage_with_context()))
    results.append(("TEST 3: fix skips non-coverage without context",
                    test_fix_allows_non_coverage_without_context()))
    results.append(("TEST 4: fix preserves tools with context",
                    test_fix_preserves_tools_with_context()))

    print()
    print("=" * 60)
    print("RESULTS")
    print("=" * 60)
    all_passed = True
    for name, result in results:
        status = "PASS" if result else "FAIL"
        if not result:
            all_passed = False
        print(f"  [{status}] {name}")

    print()
    if all_passed and result0:
        print("ALL TESTS PASSED - fix verified")
    else:
        print("SOME TESTS FAILED - review bugs above")
