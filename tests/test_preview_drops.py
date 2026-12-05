"""The preview shows what the merge will drop (review #4)."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from tests import test_resources_merge as fixtures


class Tile(SimpleNamespace):
    __hash__ = object.__hash__


class PreviewDropTests(unittest.TestCase):
    def setUp(self):
        ns = self.ns = fixtures.load_merge_methods()
        merge = self.merge = ns["Resourcesmerge"].__new__(ns["Resourcesmerge"])
        merge.node_lookup = {}
        merge._card_label_cache = {}
        merge.datatype_factory = SimpleNamespace(get_instance=lambda datatype: SimpleNamespace(
            get_display_value=lambda tile, node: tile.data[node.nodeid]["en"]["value"]))
        nodes = {"description": SimpleNamespace(nodeid="description", name="Description",
                                                datatype="string", nodegroup_id="group"),
                 "note": SimpleNamespace(nodeid="note", name="Note", datatype="string",
                                         nodegroup_id="group")}
        merge.get_node = lambda nodeid: nodes[str(nodeid)]
        merge._get_card_label = lambda nodegroupid: "Statement"
        merge._get_widget_label = lambda node, nod: node.name
        merge._get_nodegroup_preview_sort_key = lambda group: group
        merge._get_nodegroup_preview_meta = lambda group: {
            "nodegroup": group, "branch_name": "", "card_name": "Statement"}
        merge._get_ordered_tile_data_items = lambda tile: list(tile.data.items())
        merge.get_source_references_ids = lambda graphid: []
        merge._validate_incoming_references = Mock()
        merge._internal_links = Mock(return_value={"rx": {
            "relationship": "rx", "from": "source", "to": "base", "tile": None}})
        text = lambda value: {"en": {"value": value, "direction": "ltr"}}
        self.source_tile = Tile(
            tileid="source-tile", parenttile=None, nodegroup=SimpleNamespace(nodegroupid="group"),
            resourceinstance=SimpleNamespace(resourceinstanceid="source"),
            data={"description": text("Duplicate description"), "note": text("Same note")})
        base_tile = SimpleNamespace(tileid="base-tile", data={"description": text("Base description")})
        resource = SimpleNamespace(graph_id="graph", graph="graph")
        ns.update(
            Resource=SimpleNamespace(objects=SimpleNamespace(get=lambda **kw: resource)),
            Graph=SimpleNamespace(objects=SimpleNamespace(get=lambda **kw: SimpleNamespace(graphid="graph"))),
            Tile=SimpleNamespace(objects=SimpleNamespace(filter=lambda resourceinstance: (
                [base_tile] if resourceinstance == "base" else [self.source_tile]))),
            models=SimpleNamespace(Node=SimpleNamespace(objects=SimpleNamespace(get=lambda pk: None))),
        )

        def validate(*args):
            # Recorded twice, as the preview of nested cards can do.
            merge._kept_base_values = [{
                "nodeId": "description", "node": "Description", "baseTile": "base-tile",
                "sourceTile": "source-tile", "sourceResource": "source",
                "keptValue": text("Base description"), "droppedValue": text("Duplicate description"),
            }] * 2
        merge._validate_single_cards = validate
        merge.calculate_which_added_which_removed = Mock(
            return_value=(None, None, [], ["source-tile"], {}, [], []))

    def test_dropped_values_and_links_are_listed_and_conflicts_are_labelled(self):
        request = SimpleNamespace(POST={"resourceBase": "base", "mergeResources": "source"},
                                  user=SimpleNamespace(username="tester"))
        result = self.merge.get_mergeable_nodegroups(request)["data"]
        self.assertEqual(result["info"], "Yes")
        (kept,) = result["kept_base_values"]
        self.assertEqual((kept["card"], kept["label"], kept["keptText"], kept["droppedText"]),
                         ("Statement", "Description", "Base description", "Duplicate description"))
        self.assertEqual([link["relationship"] for link in result["internal_links_dropped"]], ["rx"])
        (tile,) = result["data"][0]["tiles"]
        self.assertEqual(tile["status"], "merged")
        # Only the conflicting value gets its own label; the equal note stays "merged".
        self.assertEqual(tile["tiledata"], [("Description", "Duplicate description", "kept_base"),
                                            ("Note", "Same note")])

    def test_preview_text_is_short_and_readable(self):
        preview_text = self.ns["Resourcesmerge"]._preview_text
        self.assertEqual(preview_text({"en": {"value": "Bridge"}, "fr": {"value": "Pont"}}), "Bridge / Pont")
        self.assertEqual(preview_text(None), "")
        self.assertEqual(len(preview_text("x" * 500)), 200)
        self.assertEqual(preview_text({"type": "FeatureCollection"}), '{"type": "FeatureCollection"}')


if __name__ == "__main__":
    unittest.main()
