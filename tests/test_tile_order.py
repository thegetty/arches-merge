"""Tiles moved to the base go after the base's own, so its display name does not change."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from tests.test_resources_merge import Query, load_merge_methods


class MovedTileOrderTests(unittest.TestCase):
    def setUp(self):
        self.ns = load_merge_methods()
        self.store = {}
        self.ns["Max"] = lambda field: field
        self.ns["Resource"] = SimpleNamespace(objects=SimpleNamespace(get=lambda pk: pk))
        self.ns["ResourceXResource"] = SimpleNamespace(objects=SimpleNamespace(filter=lambda **kw: Query()))
        self.ns["log_event_details"] = Mock()
        store, test = self.store, self

        class StoredTile:
            def save(self):
                if self.sortorder is None and self.tileid in store:
                    # Core numbers a NULL sortorder on save: max + 1, or 0.
                    orders = [t["sortorder"] for t in store.values() if t["resourceinstance"] == self.resourceinstance
                              and t["nodegroup"].nodegroupid == self.nodegroup.nodegroupid and t["sortorder"] is not None]
                    self.sortorder = max(orders) + 1 if orders else 0
                store[self.tileid] = dict(vars(self))

        class Tile(StoredTile):
            _meta = SimpleNamespace(label_lower="models.tile")
            objects = SimpleNamespace(filter=lambda **kw: Query(test.rows(**kw)), get=lambda pk: test.load(pk))

            def __init__(self, tileid, owner, name, sortorder, kind="personal", parenttile=None, nodegroup="names"):
                self.tileid, self.resourceinstance, self.sortorder = tileid, owner, sortorder
                self.data = {"content": {"en": {"value": name}}, "type": [kind]}
                self.parenttile, self.provisionaledits = parenttile, None
                self.nodegroup = SimpleNamespace(nodegroupid=nodegroup, cardinality="n")
                self.save()

            resourceinstance_id = property(lambda self: self.resourceinstance)
            nodegroup_id = property(lambda self: self.nodegroup.nodegroupid)
            parenttile_id = property(lambda self: self.parenttile and self.parenttile.tileid)

            def save_edit(self, **kwargs):
                pass

        self.Tile = Tile
        self.ns["Tile"] = Tile
        self.ns["models"] = SimpleNamespace(TileModel=SimpleNamespace(objects=SimpleNamespace(
            get=lambda pk: self.load(pk), filter=lambda **kw: self.Siblings(self.rows(**kw)))))
        self.merge = self.ns["Resourcesmerge"].__new__(self.ns["Resourcesmerge"])
        self.merge.user, self.merge.loadid = None, "load"
        self.merge.nodegroups = {"names": SimpleNamespace(cardinality="n")}
        self.merge._uri_tile_replacements = {}
        self.merge._serialize_obj = lambda tile: "[{}]"
        self.merge._share_graph = lambda rows: rows
        self.merge._get_uri_node_ids = lambda tile: []
        self.merge.get_node = lambda key: SimpleNamespace(datatype="string")

    class Siblings(list):
        def aggregate(self, last):
            return {"last": max((t.sortorder for t in self if t.sortorder is not None), default=None)}

        def exists(self):
            return bool(self)

        def order_by(self, field):
            # Postgres puts NULLs last and returns ties in no set order; keep the stored order here.
            return sorted(self, key=lambda t: (getattr(t, field) is None, getattr(t, field) or 0))

    def load(self, pk):
        tile = self.Tile.__new__(self.Tile)
        vars(tile).update(self.store[pk])
        return tile

    def rows(self, **kw):
        def matches(tile):
            return all(getattr(tile, key) == value for key, value in kw.items())
        return [tile for tile in map(self.load, list(self.store)) if matches(tile)]

    def run_merge(self):
        self.merge._process_merge_resource("source", "base", self.rows(resourceinstance="base"))

    def names(self, owner="base"):
        # Postgres puts NULL sortorders last.
        rows = sorted(self.rows(resourceinstance=owner), key=lambda t: (t.sortorder is None, t.sortorder or 0))
        return [(t.sortorder, t.data["content"]["en"]["value"]) for t in rows]

    def test_different_names_go_after_the_base_names(self):
        self.Tile("b0", "base", "AELST, WILLEM VAN", 0, kind="preferred")
        self.Tile("b1", "base", "A. van Aalst", 1)
        # Read back out of order, as the database may return them.
        self.Tile("s1", "source", "Aelst, G.", 1)
        self.Tile("s0", "source", "W. Werelst", 0, kind="preferred")
        self.run_merge()
        self.assertEqual(self.names(), [(0, "AELST, WILLEM VAN"), (1, "A. van Aalst"),
                                        (2, "W. Werelst"), (3, "Aelst, G.")])

    def test_base_without_names_takes_the_source_order(self):
        self.Tile("s1", "source", "Second", 1)
        self.Tile("s0", "source", "First", 0)
        self.run_merge()
        self.assertEqual(self.names(), [(0, "First"), (1, "Second")])

    def test_base_names_without_sortorder_stay_first(self):
        self.Tile("b0", "base", "AELST, WILLEM VAN", None, kind="preferred")
        self.Tile("b1", "base", "A. van Aalst", None)
        self.Tile("s0", "source", "W. Werelst", 0, kind="preferred")
        self.run_merge()
        self.assertEqual(self.names(), [(0, "AELST, WILLEM VAN"), (1, "A. van Aalst"), (2, "W. Werelst")])

    def test_the_logged_value_is_the_saved_one(self):
        # Core numbers a NULL sortorder on save; undo compares against the logged value.
        self.Tile("b0", "base", "First", None)
        logged = []
        self.merge._serialize_obj = lambda tile: logged.append(tile.sortorder) or "[{}]"
        self.merge._tile_save(self.load("b0"))
        self.assertEqual(logged, [None, 0])

    def test_saving_a_tile_of_the_same_record_keeps_its_position(self):
        self.Tile("b0", "base", "First", 0)
        self.Tile("b1", "base", "Second", 1)
        self.merge._tile_save(self.load("b0"))
        self.assertEqual(self.names(), [(0, "First"), (1, "Second")])


if __name__ == "__main__":
    unittest.main()
