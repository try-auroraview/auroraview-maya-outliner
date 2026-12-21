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

    def get_selection(self):
        return self.selected[:]


class FakeOpenMaya:
    """Minimal OpenMaya api module stub supporting message callback dispatch."""

    def __init__(self, commands):
        self.commands = commands
        self._next_id = 1
        self.callbacks = {}
        self.SelectionChanged = "SelectionChanged"
        self.SceneOpened = "SceneOpened"
        self.NewSceneOpened = "NewSceneOpened"
        self.MEventMessage = SimpleNamespace(
            getEventNames=lambda: ["SelectionChanged", "SceneOpened", "NewSceneOpened", "DagObjectCreated"],
            addEventCallback=self._register_event,
        )
        self.MDGMessage = SimpleNamespace(
            addNodeAddedCallback=lambda cb, _node_type: self._register(cb),
            addNodeRemovedCallback=lambda cb, _node_type: self._register(cb),
        )
        self.MDagMessage = SimpleNamespace(addAllDagChangesCallback=self._register)
        self.MSceneMessage = SimpleNamespace(
            kBeforeNew="kBeforeNew",
            kBeforeOpen="kBeforeOpen",
            kBeforeFileRead="kBeforeFileRead",
            addCallback=lambda message, cb: self._register(cb, message),
        )
        self.MMessage = SimpleNamespace(removeCallback=self._remove)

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
    return commands, om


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
    outliner = object.__new__(MayaOutliner)
    outliner._closing = False
    outliner._pending_refresh = False
    outliner._singleton_key = "scene-switch-test"
    outliner.api = SceneAPI(commands)
    outliner._scene_timer = timer or FakeTimer()
    outliner.dialog = object()
    emitted = []
    outliner.webview = SimpleNamespace(
        emit=lambda name, payload: emitted.append((name, payload)),
        destroy=lambda: None,
    )
    outliner._callbacks = None
    return outliner, emitted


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
    commands, om = fake_maya
    on_scene = Mock()
    callbacks = MayaCallbacks(om, Mock(), on_scene, commands)
    callbacks.start()

    # A file open begins, and Maya fires DG/DAG callbacks while the DAG is broken.
    om.fire("kBeforeOpen", scene_ready=False)
    om.fire("kAfterOpen", scene_ready=False)
    assert on_scene.call_count == 0
    assert commands.list_relatives_calls == 0

    # Once the new scene is readable, the deferred update is scheduled once.
    om.fire("SceneOpened", scene_ready=True)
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
    commands, om = fake_maya
    outliner, emitted = make_outliner(commands)
    outliner._callbacks = MayaCallbacks(
        om, outliner.send_selection_changed, outliner._schedule_scene_update, commands
    )
    outliner._callbacks.start()

    om.fire("kBeforeOpen", scene_ready=False)
    for _ in range(5):
        om.fire("kAfterOpen", scene_ready=False)
    assert outliner._scene_timer.starts == 0
    assert emitted == []

    # Timer fires while Maya is still switching: retry once, do not query invalid nodes.
    outliner._flush_scene_update()
    assert commands.list_relatives_calls == 0
    assert outliner._scene_timer.starts == 1
    assert emitted == []

    # Final retry runs after the scene is settled and coalesces all prior changes.
    commands.broken_root = False
    outliner._flush_scene_update()
    assert [name for name, _ in emitted] == ["scene_updated", "selection_changed"]
    assert emitted[0][1]["nodes"][0]["path"] == "|persp"
    outliner._dispose()


def test_vanished_node_during_flush_retries_instead_of_crashing():
    commands = FakeCommands(invalid_nodes=["|group1"])
    outliner, emitted = make_outliner(commands)
    outliner.send_scene_update()
    assert emitted == []
    assert outliner._scene_timer.active is True

    commands.invalid_nodes.clear()
    outliner._flush_scene_update()
    assert [name for name, _ in emitted] == ["scene_updated", "selection_changed"]


def test_close_cancels_pending_refresh_and_callbacks(fake_maya):
    commands, om = fake_maya
    outliner, emitted = make_outliner(commands)
    outliner._callbacks = MayaCallbacks(
        om, outliner.send_selection_changed, outliner._schedule_scene_update, commands
    )
    outliner._callbacks.start()
    om.fire("kBeforeOpen", scene_ready=False)
    timer = outliner._scene_timer
    calls = outliner._callbacks
    outliner._dispose()
    assert outliner._pending_refresh is False
    assert timer.active is False
    assert not calls.ids
    outliner._flush_scene_update()
    assert emitted == []
