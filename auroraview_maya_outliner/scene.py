"""Maya scene operations, independent of Qt and AuroraView for host-side tests."""

import threading


class StaleSceneNodeError(RuntimeError):
    """A DAG node became invalid while the hierarchy was being read."""


def _scene_ready(commands):
    """Return False while Maya exposes a transient invalid DAG root."""
    if commands is None:
        return True
    try:
        roots = commands.ls(assemblies=True, long=True) or []
    except (RuntimeError, TypeError, ValueError):
        return False
    return all(path and path.strip("|") for path in roots)


class SceneAPI:
    """The only Maya commands exposed to the frontend. DAG paths are identities."""

    def __init__(self, commands=None, on_change=None):
        if commands is None:
            import maya.cmds as commands
        self._cmds = commands
        self._on_change = on_change or (lambda: None)

    def _check_thread(self):
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("Maya scene operations must run on Maya's main thread.")

    def _path(self, name):
        self._check_thread()
        matches = self._cmds.ls(name, long=True) or []
        if len(matches) != 1:
            raise ValueError("Node is missing or ambiguous: {}".format(name))
        return matches[0]

    def _changed(self, **result):
        self._on_change()
        return dict(ok=True, **result)

    def get_selection(self):
        self._check_thread()
        return self._cmds.ls(selection=True, long=True, objectsOnly=True) or []

    def is_scene_ready(self):
        """Return False while a scene switch exposes transient invalid DAG roots."""
        self._check_thread()
        return _scene_ready(self._cmds)

    def get_scene_hierarchy(self):
        self._check_thread()
        if not self.is_scene_ready():
            raise RuntimeError("Maya scene hierarchy is not settled yet.")
        roots = self._cmds.ls(assemblies=True, long=True) or []
        selected = set(self.get_selection())

        def node(path, parent=None):
            try:
                children = self._cmds.listRelatives(path, children=True, fullPath=True) or []
                kind = self._cmds.nodeType(path)
                visible = True
                if self._cmds.attributeQuery("visibility", node=path, exists=True):
                    visible = bool(self._cmds.getAttr(path + ".visibility"))
            except (RuntimeError, TypeError, ValueError) as error:
                raise StaleSceneNodeError("Maya scene node is no longer valid: {}".format(path)) from error
            return {
                "name": path.rsplit("|", 1)[-1], "path": path, "parent": parent,
                "type": "group" if kind == "transform" and not children else kind,
                "visible": visible, "selected": path in selected,
                "children": [node(child, path) for child in children],
            }

        return [node(path) for path in roots]

    def select_node(self, node_name):
        return self.select_multiple_nodes([node_name])

    def select_multiple_nodes(self, node_names):
        self._check_thread()
        paths = [self._path(name) for name in node_names]
        if paths:
            self._cmds.select(paths, replace=True)
        else:
            self._cmds.select(clear=True)
        return {"ok": True, "nodes": self.get_selection()}

    def set_visibility(self, node_name, visible=True):
        self._cmds.setAttr(self._path(node_name) + ".visibility", bool(visible))
        return self._changed()

    def create_node(self, type="transform", name="group"):
        self._check_thread()
        if type != "transform":
            raise ValueError("This demo creates transform groups only.")
        return self._changed(node=self._cmds.createNode(type, name=name))

    def delete_node(self, node_name):
        self._cmds.delete(self._path(node_name))
        return self._changed()

    def rename_node(self, old_name, new_name):
        if not new_name or "|" in new_name:
            raise ValueError("Use a non-empty leaf name, without a DAG path.")
        return self._changed(node=self._cmds.rename(self._path(old_name), new_name))

    def parent_nodes(self, child_name, parent_name=None):
        child = self._path(child_name)
        if parent_name is None:
            result = self._cmds.parent(child, world=True)
        else:
            parent = self._path(parent_name)
            if parent == child or parent.startswith(child + "|"):
                raise ValueError("A node cannot be parented to itself or its descendant.")
            result = self._cmds.parent(child, parent)
        return self._changed(nodes=result)

    def group_nodes(self, node_name):
        return self._changed(node=self._cmds.group(self._path(node_name), name="group"))

    def ungroup_nodes(self, node_name):
        return self._changed(nodes=self._cmds.ungroup(self._path(node_name)))

    def duplicate_node(self, node_name):
        return self._changed(nodes=self._cmds.duplicate(self._path(node_name), returnRootsOnly=True))

    def hide_in_outliner(self, node_name):
        self._cmds.setAttr(self._path(node_name) + ".hiddenInOutliner", True)
        return self._changed()

    def create_quick_select_set(self, node_name, set_name=None):
        return self._changed(node=self._cmds.sets(self._path(node_name), name=set_name or "quickSelectSet"))


class MayaCallbacks:
    """Register once; remove every callback on close or partial setup failure."""

    # Maya wraps every file read in a before/after pair (new, open, import or
    # reference), so the pair is the load boundary even when SceneOpened never fires.
    _BEFORE_LOAD_MESSAGES = ("kBeforeNew", "kBeforeOpen", "kBeforeImport", "kBeforeReference")
    _AFTER_LOAD_MESSAGES = ("kAfterNew", "kAfterOpen", "kAfterImport", "kAfterReference")
    _MAX_LOAD_DEPTH = 8
    _MAX_PENDING_RETRIES = 20

    def __init__(self, api, on_selection, on_scene, commands=None, is_scene_ready=None):
        self._api = api
        self._cmds = commands
        self._is_scene_ready = is_scene_ready
        self._on_selection = on_selection
        self._on_scene = on_scene
        self.ids = []
        self._load_depth = 0
        self._pending_refresh = 0

    def _begin_load(self, *_args):
        if self._load_depth < self._MAX_LOAD_DEPTH:
            self._load_depth += 1

    def _end_load(self, *_args):
        self._load_depth = max(0, self._load_depth - 1)
        if self._load_depth:
            return
        ready = self._is_scene_ready() if self._is_scene_ready is not None else _scene_ready(self._cmds)
        if not ready:
            self._pending_refresh = max(self._pending_refresh, 1)
            return
        # Always schedule one refresh when the load completes, even if no
        # intermediate DG/DAG callback asked for one.
        self._pending_refresh = 0
        self._on_scene()

    def _safe_on_scene(self, *args):
        # Scene teardown fires DG/DAG callbacks while the DAG is partially rebuilt;
        # querying it there can crash Maya, so defer a bounded refresh.
        ready = self._is_scene_ready() if self._is_scene_ready is not None else _scene_ready(self._cmds)
        if self._load_depth or not ready:
            if self._pending_refresh < self._MAX_PENDING_RETRIES:
                self._pending_refresh += 1
            return
        self._pending_refresh = 0
        self._on_scene(*args)

    def start(self):
        if self.ids:
            return
        try:
            events = set(self._api.MEventMessage.getEventNames())
            scene_message = getattr(self._api, "MSceneMessage", None)
            if scene_message is not None:
                # Nested file reads can begin before an outer open completes.
                for name, callback in (
                    [(name, self._begin_load) for name in self._BEFORE_LOAD_MESSAGES]
                    + [(name, self._end_load) for name in self._AFTER_LOAD_MESSAGES]
                ):
                    if hasattr(scene_message, name):
                        self.ids.append(
                            scene_message.addCallback(getattr(scene_message, name), callback)
                        )
            self.ids.append(self._api.MEventMessage.addEventCallback("SelectionChanged", self._on_selection))
            for name in ("SceneOpened", "NewSceneOpened", "DagObjectCreated", "Undo", "Redo", "NameChanged"):
                if name in events:
                    self.ids.append(self._api.MEventMessage.addEventCallback(name, self._safe_on_scene))
            self.ids.append(self._api.MDGMessage.addNodeAddedCallback(self._safe_on_scene, "dependNode"))
            self.ids.append(self._api.MDGMessage.addNodeRemovedCallback(self._safe_on_scene, "dependNode"))
            self.ids.append(self._api.MDagMessage.addAllDagChangesCallback(self._safe_on_scene))
        except Exception:
            self.close()
            raise

    def close(self):
        callback_ids, self.ids = self.ids, []
        errors = []
        for callback_id in callback_ids:
            try:
                self._api.MMessage.removeCallback(callback_id)
            except Exception as error:
                self.ids.append(callback_id)
                errors.append(error)
        if errors:
            raise errors[0]
