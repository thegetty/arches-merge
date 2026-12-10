"""Relationships made in the Related Resources manager have no tile and no node (issue #23).

These run run_load_task end to end on the in-memory store, with the real relationship
helpers (_resource_x_resource_save/_delete), _internal_links and _drop_internal_links.
"""
import copy
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock
from uuid import UUID

from tests import test_resources_merge as fixtures

LOAD_ID = "00000000-0000-0000-0000-0000000000aa"


class Relation(SimpleNamespace):
    """A resource_x_resource row that persists into the fixture store like a model."""
    store = None

    def save(self):
        Relation.store[self.resourcexid] = copy.deepcopy(self)

    def delete(self):
        Relation.store.pop(self.resourcexid)


class ManagerLinkTests(unittest.TestCase):
    def setUp(self):
        h = self.h = fixtures.UriMergeTests("runTest")
        h.setUp()
        Relation.store = h.relations
        merge, ns = h.merge, h.ns
        merge.loadid = LOAD_ID
        merge.user = SimpleNamespace(username="tester")
        # Real relationship helpers: only the ORM boundary below is faked.
        del merge._resource_x_resource_save
        del merge._resource_x_resource_delete
        changes = MagicMock()
        changes.order_by.return_value.all.side_effect = lambda: list(reversed(h.logs))

        class EditLog(SimpleNamespace):
            objects = SimpleNamespace(filter=lambda **kw: changes)

            def save(self):
                h.logs.append(self)

        def serialize(fmt, objects, **kwargs):
            (obj,) = objects
            return ("relation", obj.resourcexid, copy.deepcopy(obj))

        ns.update(
            EditLog=EditLog, UUID=UUID, RXR_NODE_FIELD="nodeid", transaction=MagicMock(),
            serializers=SimpleNamespace(serialize=serialize, deserialize=h.deserialize),
            GeoJSONGeometry=Mock(), connection=MagicMock(),
            models=SimpleNamespace(TileModel=SimpleNamespace(objects=Mock())),
        )
        ns["ResourceXResource"].objects.get = lambda pk: copy.deepcopy(h.relations[pk])
        rows = ns["models"].TileModel.objects.filter.return_value
        rows.values_list.return_value = []
        # The single-card check reads source tiles as plain rows; id lookups stay empty.
        class Rows(fixtures.Query):
            def values_list(self, *fields, **kwargs):
                return []
        ns["models"].TileModel.objects.filter.side_effect = (
            lambda **kw: Rows(h.filter_tiles(**kw)) if "resourceinstance" in kw else rows)
        self.event = SimpleNamespace(status="running", load_details={}, save=Mock(),
                                     refresh_from_db=Mock())
        ns["LoadEvent"] = SimpleNamespace(objects=SimpleNamespace(get=lambda **kw: self.event))
        for name, value in {
            "_validate_incoming_references": None, "_get_tiles_info": ([], None),
            "_count_related_resources": (0, []), "_count_source_references": (0, []),
            "_count_source_references_excluded_tiles": (0, []),
            "calculate_number_of_tiles_per_nodegroup_baseresource": ({}, None),
            "build_dict_merge_resources_tiles_per_nodegroup": ({}, {}, None),
            "calculate_number_added_deleted_merge_resource": {}, "update_tile_status": [],
            "_build_change_summary": {}, "_resource_delete": None, "get_tiles_value": None,
            "_refresh_resource_indexes": None,
        }.items():
            setattr(merge, name, Mock(return_value=value))
        h.add_tile("base-name", "base", group="names", data={"name": "Base"})

    def relate(self, relid, source, target, tile=None):
        self.h.relations[relid] = Relation(
            resourcexid=relid, resourceinstanceidfrom=source, resourceinstanceidto=target,
            tileid=tile, nodeid=None)

    def relations_have_nodes(self, nodes):
        # Node-backed links: the node's nodegroup is logged with each edit.
        for relid, node in nodes.items():
            self.h.relations[relid].nodeid = SimpleNamespace(pk=node, nodegroup_id=node + "-group")

    def merge_and_undo(self, expect):
        h = self.h
        before = h.snapshot()
        result = h.merge.run_load_task("user", LOAD_ID, "base", ["source"])
        self.assertTrue(result["success"], result)
        expect()
        h.merge.reverse_edit_log_entries(LOAD_ID)
        self.assertEqual(h.snapshot(), before)
        return result

    def test_other_to_duplicate_is_repointed_to_base(self):
        self.relate("rx", "peer", "source")
        def expect():
            self.assertEqual(self.h.relations["rx"].resourceinstanceidfrom, "peer")
            self.assertEqual(self.h.relations["rx"].resourceinstanceidto, "base")
        self.merge_and_undo(expect)

    def test_duplicate_to_other_is_moved_to_base(self):
        self.relate("rx", "source", "peer")
        def expect():
            self.assertEqual(self.h.relations["rx"].resourceinstanceidfrom, "base")
            self.assertEqual(self.h.relations["rx"].resourceinstanceidto, "peer")
            self.assertEqual(self.event.load_details["changeSummary"]["droppedInternalLinks"], [])
        self.merge_and_undo(expect)

    def test_links_between_base_and_duplicate_are_dropped_in_both_directions(self):
        for source, target in (("base", "source"), ("source", "base")):
            with self.subTest(source=source, target=target):
                self.setUp()
                self.relate("rx", source, target)
                def expect():
                    self.assertNotIn("rx", self.h.relations)
                    dropped = self.event.load_details["changeSummary"]["droppedInternalLinks"]
                    self.assertEqual([(d["relationship"], d["tile"], d["baseTile"]) for d in dropped],
                                     [("rx", None, None)])
                self.merge_and_undo(expect)

    def test_tile_backed_incoming_link_still_rewrites_its_tile(self):
        self.h.add_tile("peer-tile", "peer", group="refs",
                        data={"refs": [{"resourceId": "source", "resourceXresourceId": "rx"}]})
        self.relate("rx", "peer", "source", tile="peer-tile")
        self.relate("manager", "peer", "source")
        def expect():
            self.assertEqual(self.h.tiles["peer-tile"].data["refs"][0]["resourceId"], "base")
            for relid in ("rx", "manager"):
                self.assertEqual(self.h.relations[relid].resourceinstanceidto, "base")
        self.merge_and_undo(expect)

    def test_emptied_required_node_deletes_its_tile_and_children_with_exact_undo(self):
        # Review #7: a required "part of" pointing at the duplicate would be left empty.
        h = self.h
        default_node = h.merge.get_node
        h.merge.get_node = lambda key: SimpleNamespace(
            **vars(default_node(key)), isrequired=key in ("part", "refs"))
        part = h.add_tile("base-part", "base", group="part",
                          data={"part": [{"resourceId": "source", "resourceXresourceId": "rx"}]})
        h.add_tile("base-part-note", "base", group="note", parent=part,
                   data={"refs": [{"resourceId": "peer", "resourceXresourceId": "rp"}]})
        self.relate("rx", "base", "source", tile="base-part")
        self.relate("rp", "base", "peer", tile="base-part-note")
        self.relations_have_nodes({"rx": "part", "rp": "refs"})
        # The preview predicts the tile deletion.
        self.assertTrue(h.merge._internal_links(["base", "source"])["rx"]["tileWillBeDeleted"])
        def expect():
            self.assertNotIn("base-part", h.tiles)
            self.assertNotIn("base-part-note", h.tiles)
            self.assertEqual(set(h.relations), set())
            dropped = self.event.load_details["changeSummary"]["droppedInternalLinks"]
            self.assertEqual([(d["relationship"], d["nodeId"], d["tileDeleted"], d.get("removedWithTile"))
                              for d in dropped], [("rx", "part", True, ["rp"])])
        self.merge_and_undo(expect)

    def test_optional_node_keeps_its_tile_and_is_saved_once(self):
        h = self.h
        h.add_tile("base-part", "base", group="part", data={
            "part": [{"resourceId": "source", "resourceXresourceId": "rx"}], "note": "kept"})
        self.relate("rx", "base", "source", tile="base-part")
        self.relations_have_nodes({"rx": "part"})
        self.assertFalse(h.merge._internal_links(["base", "source"])["rx"]["tileWillBeDeleted"])
        def expect():
            self.assertEqual(h.tiles["base-part"].data, {"part": None, "note": "kept"})
            saves = [log for log in h.logs if log.edittype == "tile edit" and log.oldvalue[1] == "base-part"]
            # One save re-points the reference to the base, one drops it.
            self.assertEqual(len(saves), 2)
        self.merge_and_undo(expect)

    def test_load_log_keeps_ids_and_node_names_not_values(self):
        kept = {"nodeId": "geom", "node": "Geometry", "baseTile": "base-name", "sourceTile": "source-geom",
                "sourceResource": "source", "keptValue": {"features": ["large"]},
                "droppedValue": {"features": ["larger"]}}
        def validate(*args):
            self.h.merge._kept_base_values = [dict(kept)]
        self.h.merge._validate_single_cards = validate
        self.h.merge.run_load_task("user", LOAD_ID, "base", ["source"])
        summary = self.event.load_details["changeSummary"]["keptBaseValues"]
        self.assertEqual(summary, [{k: v for k, v in kept.items() if not k.endswith("Value")}])

    def test_delete_and_edit_logs_record_no_nodegroup_for_manager_links(self):
        self.relate("rx", "source", "base")
        self.h.merge.run_load_task("user", LOAD_ID, "base", ["source"])
        rxr_logs = [log for log in self.h.logs if log.edittype.startswith("resourcexresource")]
        self.assertEqual([log.edittype for log in rxr_logs],
                         ["resourcexresource edit", "resourcexresource delete"])
        self.assertTrue(all(log.nodegroupid is None for log in rxr_logs))


if __name__ == "__main__":
    unittest.main()
