"""Scene-switch regression coverage with mocked OpenMaya and maya.cmds."""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from auroraview_maya_outliner.maya_outliner import MayaOutliner
from auroraview_maya_outliner.scene import MayaCallbacks, SceneAPI


class FakeCommands:
    """Maya cmds stand-in that can simulate an invalid root during a file open."""

    def __init__(self, roots=None, broken_root=False, invalid_nodes=()):
        self.roots = list(roots if roots is not None else ["|persp", "|group1"])
        self.children = {"|persp": [], "|group1": ["|group1|shape1"], "|group1|shape1": []}
        self.selected = []
        self.broken_root = broken_root
        self.invalid_nodes = set(invalid_nodes)
        self.list_relatives_calls = 0

    def ls(self, *args, **kwargs):
        if kwargs.get("assemblies"):
            return ["|"] + self.roots if self.broken_root else self.roots[:]
        if kwargs.get("selection"):
            return self.selected[:]
        return self.roots[:]

    def listRelatives(self, path, **_kwargs):
        self.list_relatives_calls += 1
        if path == "|" or path in self.invalid_nodes:
            raise TypeError("Invalid DAG object: {}".format(path))
        return self.children.get(path, [])[:]

    def nodeType(self, _path):
        return "transform"

    def attributeQuery(self, *_args, **_kwargs):
        return False


class FakeOpenMaya:
    """Minimal OpenMaya api module stub supporting message callback dispatch."""

    def __init__(self, commands):
        self.commands = commands
        self._next_id = 1
        self.callbacks = {}
        self.MEventMessage = SimpleNamespace(
            getEventNames=lambda: ["SelectionChanged", "SceneOpened", "NewSceneOpened", "DagObjectCreated"],
            addEventCallback=self._register_event,
        )
        self.MDGMessage = SimpleNamespace(
            addNodeAddedCallback=lambda cb, _node_type: self._register(cb),
            addNodeRemovedCallback=lambda cb, _node_type: self._register(cb),
        )
        self.MDagMessage = SimpleNamespace(addAllDagChangesCallback=self._register)
        scene_message = SimpleNamespace(
            kBeforeNew="kBeforeNew",
            kBeforeOpen="kBeforeOpen",
            kBeforeImport="kBeforeImport",
            kBeforeReference="kBeforeReference",
            kAfterNew="kAfterNew",
            kAfterOpen="kAfterOpen",
            kAfterImport="kAfterImport",
            kAfterReference="kAfterReference",
            addCallback=lambda message, cb: self._register(cb, message),
        )
        self.MSceneMessage = scene_message
        self.MMessage = SimpleNamespace(removeCallback=self._remove)

    def assert_subscribed(self, *tags):
        for tag in tags:
            assert tag in self.callbacks_by_tag(), "Message is not subscribed: {}".format(tag)

    def callbacks_by_tag(self):
        return {tag for _cb, tag in self.callbacks.values() if tag is not None}

    def _register_event(self, name, callback):
        return self._register(callback, name)

    def _register(self, callback, tag=None):
        callback_id = self._next_id
        self._next_id += 1
        self.callbacks[callback_id] = (callback, tag)
        return callback_id

    def _remove(self, callback_id):
        self.callbacks.pop(callback_id, None)

    def fire(self, tag, scene_ready=True, *args):
        self.commands.broken_root = not scene_ready
        for callback, registered_tag in list(self.callbacks.values()):
            if registered_tag == tag:
                callback(*args)


@pytest.fixture
def fake_maya(monkeypatch):
    commands = FakeCommands()
    om = FakeOpenMaya(commands)
    api = SceneAPI(commands)
    maya_pkg = ModuleType("maya")
    api_pkg = ModuleType("maya.api")
    api_pkg.OpenMaya = om
    cmds_mod = ModuleType("maya.cmds")
    for name in dir(commands):
        if not name.startswith("_"):
            setattr(cmds_mod, name, getattr(commands, name))
    monkeypatch.setitem(sys.modules, "maya", maya_pkg)
    monkeypatch.setitem(sys.modules, "maya.api", api_pkg)
    monkeypatch.setitem(sys.modules, "maya.api.OpenMaya", om)
    monkeypatch.setitem(sys.modules, "maya.cmds", cmds_mod)
    return commands, om, api


class FakeTimer:
    def __init__(self):
        self.active = False
        self.starts = 0

    def isActive(self):
        return self.active

    def start(self):
        self.active = True
        self.starts += 1

    def stop(self):
        self.active = False


def make_outliner(commands, timer=None):
    outliner = MayaOutliner(api=SceneAPI(commands))
    outliner._closing = False
    outliner._singleton_key = "scene-switch-test"
    outliner._scene_timer = timer or FakeTimer()
    outliner.dialog = object()
    emitted = []
    outliner.webview = SimpleNamespace(
        emit=lambda name, payload: emitted.append((name, payload)),
        destroy=lambda: None,
    )
    outliner._callbacks = None
    return outliner, emitted


def make_callbacks(om, outliner, api):
    return MayaCallbacks(
        om,
        outliner.send_selection_changed,
        outliner._schedule_scene_update,
        commands=api._cmds,
        is_scene_ready=api.is_scene_ready,
    )


def test_hierarchy_rejects_invalid_root_before_list_relatives():
    commands = FakeCommands(broken_root=True)
    with pytest.raises(RuntimeError, match="not settled"):
        SceneAPI(commands).get_scene_hierarchy()
    assert commands.list_relatives_calls == 0


def test_hierarchy_wraps_vanished_node_error():
    commands = FakeCommands(invalid_nodes=["|group1"])
    with pytest.raises(RuntimeError, match="no longer valid"):
        SceneAPI(commands).get_scene_hierarchy()


def test_scene_open_callbacks_are_deferred_until_scene_is_ready(fake_maya):
    commands, om, api = fake_maya
    on_scene = Mock()
    callbacks = MayaCallbacks(om, Mock(), on_scene, api._cmds)
    callbacks.start()
    om.assert_subscribed("kBeforeOpen", "kAfterOpen", "SceneOpened")

    # A file open begins, and Maya fires DG/DAG callbacks while the DAG is broken.
    om.fire("kBeforeOpen", scene_ready=False)
    om.fire("DagObjectCreated", scene_ready=False)
    assert on_scene.call_count == 0
    assert commands.list_relatives_calls == 0

    # Once the new scene is readable, the deferred update is scheduled once.
    om.fire("kAfterOpen", scene_ready=True)
    assert on_scene.call_count == 1
    callbacks.close()


def test_reference_without_scene_opened_unlocks_and_refreshes(fake_maya):
    commands, om, api = fake_maya
    on_scene = Mock()
    callbacks = MayaCallbacks(om, Mock(), on_scene, api._cmds)
    callbacks.start()
    om.assert_subscribed("kBeforeReference", "kAfterReference", "DagObjectCreated")

    # A referenced file read has no SceneOpened event; the matching after
    # message alone must unlock and schedule one refresh.
    om.fire("kBeforeReference", scene_ready=False)
    assert on_scene.call_count == 0
    assert commands.list_relatives_calls == 0

    om.fire("kAfterReference", scene_ready=True)
    assert on_scene.call_count == 1
    callbacks.close()


def test_nested_file_read_requires_matching_outer_end_event(fake_maya):
    commands, om, api = fake_maya
    on_scene = Mock()
    callbacks = MayaCallbacks(om, Mock(), on_scene, api._cmds)
    callbacks.start()
    om.assert_subscribed("kBeforeOpen", "kBeforeReference", "kAfterReference", "kAfterOpen")

    om.fire("kBeforeOpen", scene_ready=False)
    om.fire("kBeforeReference", scene_ready=False)
    om.fire("kAfterReference", scene_ready=True)
    assert on_scene.call_count == 0

    om.fire("kAfterOpen", scene_ready=True)
    assert on_scene.call_count == 1
    callbacks.close()


def test_transient_dag_during_scene_opened_still_schedules_refresh(fake_maya):
    commands, om, api = fake_maya
    on_scene = Mock()
    callbacks = MayaCallbacks(om, Mock(), on_scene, api._cmds)
    callbacks.start()
    om.assert_subscribed("kBeforeOpen", "kAfterOpen")

    om.fire("kBeforeOpen", scene_ready=False)
    om.fire("SceneOpened", scene_ready=False)
    assert on_scene.call_count == 0

    # When the open finishes with a transient invalid DAG, the deferred timer
    # is still started so the outliner cannot stay stuck on the old scene.
    om.fire("kAfterOpen", scene_ready=False)
    assert on_scene.call_count == 1
    callbacks.close()


def test_load_depth_is_bounded_against_unbalanced_before_messages(fake_maya):
    _commands, om, api = fake_maya
    on_scene = Mock()
    callbacks = MayaCallbacks(om, Mock(), on_scene, api._cmds)
    callbacks.start()

    for _ in range(MayaCallbacks._MAX_LOAD_DEPTH + 5):
        om.fire("kBeforeOpen", scene_ready=False)
    assert callbacks._load_depth == MayaCallbacks._MAX_LOAD_DEPTH

    for _ in range(MayaCallbacks._MAX_LOAD_DEPTH):
        om.fire("kAfterOpen", scene_ready=True)
    assert on_scene.call_count == 1
    callbacks.close()


def test_maya_callbacks_without_scene_message_still_check_readiness():
    commands = FakeCommands(broken_root=True)
    om = FakeOpenMaya(commands)
    del om.MSceneMessage
    on_scene = Mock()
    callbacks = MayaCallbacks(om, Mock(), on_scene, commands)
    callbacks.start()
    om.fire("DagObjectCreated", scene_ready=False)
    assert on_scene.call_count == 0
    om.fire("DagObjectCreated", scene_ready=True)
    assert on_scene.call_count == 1
    callbacks.close()


def test_deferred_update_coalesces_reentrant_callbacks(fake_maya):
    commands, om, api = fake_maya
    outliner, emitted = make_outliner(commands)
    outliner._callbacks = make_callbacks(om, outliner, api)
    outliner._callbacks.start()
    om.assert_subscribed("kBeforeOpen", "kAfterOpen", "DagObjectCreated")

    om.fire("kBeforeOpen", scene_ready=False)
    for _ in range(5):
        om.fire("DagObjectCreated", scene_ready=False)
    assert outliner._scene_timer.starts == 0
    assert emitted == []

    # The outer load end starts the single-shot timer even while the DAG is invalid.
    om.fire("kAfterOpen", scene_ready=False)
    assert outliner._scene_timer.starts == 1
    assert outliner._scene_timer.active is True
    assert emitted == []

    # Timer fires while Maya is still switching: no invalid-node query, one retry.
    outliner._scene_timer.active = False
    outliner._flush_scene_update()
    assert commands.list_relatives_calls == 0
    assert outliner._scene_timer.starts == 2
    assert emitted == []

    # Final retry runs after the scene is settled and coalesces all prior changes.
    commands.broken_root = False
    outliner._scene_timer.active = False
    outliner._flush_scene_update()
    assert [name for name, _ in emitted] == ["scene_updated", "selection_changed"]
    assert emitted[0][1]["nodes"][0]["path"] == "|persp"
    outliner._dispose()


def test_invalid_dag_after_load_starts_single_shot_timer(fake_maya):
    commands, om, api = fake_maya
    outliner, emitted = make_outliner(commands)
    outliner._callbacks = make_callbacks(om, outliner, api)
    outliner._callbacks.start()

    om.fire("kBeforeOpen", scene_ready=False)
    om.fire("kAfterOpen", scene_ready=False)
    assert outliner._scene_timer.starts == 1
    assert outliner._scene_timer.active is True
    assert emitted == []

    commands.broken_root = False
    outliner._scene_timer.active = False
    outliner._flush_scene_update()
    assert [name for name, _ in emitted] == ["scene_updated", "selection_changed"]
    assert outliner._retry_count == 0
    outliner._dispose()


def test_retry_works_on_fresh_outliner_without_prior_schedule():
    commands = FakeCommands(broken_root=True)
    outliner, emitted = make_outliner(commands)
    assert outliner._retry_count == 0
    outliner._flush_scene_update()
    assert emitted == []
    assert outliner._scene_timer.active is True
    assert outliner._retry_count == 1


def test_vanished_node_during_flush_retries_instead_of_crashing():
    commands = FakeCommands(invalid_nodes=["|group1"])
    outliner, emitted = make_outliner(commands)
    outliner._schedule_scene_update()
    outliner._flush_scene_update()
    assert emitted == []
    assert outliner._scene_timer.active is True

    commands.invalid_nodes.clear()
    outliner._scene_timer.active = False
    outliner._flush_scene_update()
    assert [name for name, _ in emitted] == ["scene_updated", "selection_changed"]


def test_retry_budget_stops_bounded_then_resets_on_success():
    commands = FakeCommands(broken_root=True)
    outliner, _emitted = make_outliner(commands)
    for _ in range(MayaOutliner._MAX_REFRESH_RETRIES + 5):
        outliner._scene_timer.active = False
        outliner._flush_scene_update()
    assert outliner._retry_count == MayaOutliner._MAX_REFRESH_RETRIES
    assert outliner._scene_timer.active is False

    commands.broken_root = False
    outliner._flush_scene_update()
    assert outliner._retry_count == 0


def test_non_stale_runtime_error_is_not_swallowed():
    commands = FakeCommands()
    outliner, emitted = make_outliner(commands)
    outliner.api.get_scene_hierarchy = Mock(side_effect=RuntimeError("unexpected host failure"))
    with pytest.raises(RuntimeError, match="unexpected host failure"):
        outliner._flush_scene_update()
    assert emitted == []


def test_close_cancels_pending_refresh_and_callbacks(fake_maya):
    commands, om, api = fake_maya
    outliner, emitted = make_outliner(commands)
    outliner._callbacks = make_callbacks(om, outliner, api)
    outliner._callbacks.start()
    om.fire("kBeforeOpen", scene_ready=False)
    timer = outliner._scene_timer
    calls = outliner._callbacks
    outliner._dispose()
    assert outliner._retry_count == 0
    assert timer.active is False
    assert not calls.ids
    outliner._flush_scene_update()
    assert emitted == []
