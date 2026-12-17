"""Database-free checks of production methods; ORM persistence needs host acceptance."""
import ast
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock


def load_merge_methods():
    path = Path(__file__).resolve().parents[1] / "arches_resource_merge/etl_modules/Resources_merge.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    body = []
    for item in tree.body:
        if isinstance(item, ast.FunctionDef):
            body.append(item)
        elif isinstance(item, ast.ClassDef) and item.name == "SnapshotJSONEncoder":
            body.append(item)
        elif isinstance(item, ast.ClassDef) and item.name == "Resourcesmerge":
            item.bases = []
            item.decorator_list = []
            for method in item.body:
                if isinstance(method, ast.FunctionDef):
                    method.decorator_list = [d for d in method.decorator_list
                                             if isinstance(d, ast.Name) and d.id == "staticmethod"]
            body.append(item)
    module = ast.parse("from __future__ import annotations\nimport json")
    module.body.extend(body)
    namespace = {"RXR_FROM_FIELD": "resourceinstanceidfrom", "RXR_TO_FIELD": "resourceinstanceidto",
                 "RXR_TILE_FIELD": "tileid", "RXR_NODE_FIELD": "nodeid",
                 "DjangoJSONEncoder": json.JSONEncoder, "datetime": datetime, "transaction": MagicMock()}
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), namespace)
    return namespace


class Query(list):
    def exists(self):
        return bool(self)

    def select_related(self, *fields):
        return self


class FakeTile(SimpleNamespace):
    """Like the model, parenttile_id follows parenttile."""
    @property
    def parenttile_id(self):
        return self.parenttile.tileid if self.parenttile else None


# Arches 7.6 datatypes whose collects_multiple_values() returns True.
LIST_DATATYPES = {"concept-list", "domain-value-list", "file-list", "resource-instance-list"}
LIST_DATATYPE_FACTORY = SimpleNamespace(get_instance=lambda datatype: SimpleNamespace(
    collects_multiple_values=lambda: datatype in LIST_DATATYPES))


class TimestampSnapshotTests(unittest.TestCase):
    def test_snapshot_keeps_datetime_precision_and_standard_json_shape(self):
        ns = load_merge_methods()
        merge = ns["Resourcesmerge"].__new__(ns["Resourcesmerge"])
        # The local harness has no Django; reproduce its millisecond default at the boundary.
        class MillisecondEncoder(json.JSONEncoder):
            def default(self, value):
                return value.isoformat(timespec="milliseconds")

        def serialize(format, objects, **kwargs):
            fields = {"createdtime": objects[0], "name": "Original", "value": None}
            kwargs.setdefault("cls", MillisecondEncoder)
            return json.dumps([{"model": "models.resourceinstance", "pk": "resource", "fields": fields}],
                              **kwargs)
        ns["serializers"] = SimpleNamespace(serialize=serialize)
        for tz in (None, timezone.utc, timezone(timedelta(hours=2))):
            for microsecond in (0, 1, 123456, 999999):
                value = datetime(2026, 10, 20, 12, 34, 56, microsecond, tzinfo=tz)
                with self.subTest(value=value):
                    snapshot = json.loads(merge._serialize_obj(value))[0]
                    encoded = snapshot["fields"]["createdtime"]
                    self.assertEqual(datetime.fromisoformat(encoded), value)
                    self.assertEqual(snapshot["pk"], "resource")
                    self.assertIsNone(snapshot["fields"]["value"])

    def test_snapshot_encoder_retains_parent_encoder_for_other_types(self):
        encoder = load_merge_methods()["SnapshotJSONEncoder"]()
        self.assertEqual(encoder.encode({"count": 3, "values": [True, None]}),
                         '{"count": 3, "values": [true, null]}')
        with self.assertRaises(TypeError):
            encoder.encode({"unsupported": {1}})


class ResourcesMergeTests(unittest.TestCase):
    def setUp(self):
        self.ns = load_merge_methods()
        self.merge = self.ns["Resourcesmerge"].__new__(self.ns["Resourcesmerge"])
        self.merge.get_node = lambda key: SimpleNamespace(datatype="concept-list")
        self.merge.datatype_factory = LIST_DATATYPE_FACTORY
        self.merge._tile_save = Mock()
        self.merge._tile_delete = Mock()
        self.merge._resource_x_resource_save = Mock()
        self.merge._resource_x_resource_delete = Mock()
        self.ns["Resource"] = SimpleNamespace(objects=SimpleNamespace(get=Mock(return_value="base")))
        self.relation = SimpleNamespace(resourceinstanceidfrom="source", tileid="source-tile")
        self.ns["ResourceXResource"] = SimpleNamespace(objects=SimpleNamespace(filter=Mock(return_value=[self.relation])))

    def tile(self, id, value, **kwargs):
        return FakeTile(tileid=id, data={"type": copy.deepcopy(value)}, sortorder=0,
                        resourceinstance="source", parenttile=None, **kwargs)

    def test_source_reference_preview_counts_blank_and_scalar_fields(self):
        for value, expected in [(None, 0), ([], 0), ({"resourceId": "peer"}, 1),
                                ([None, {}, {"resourceId": None}, {"resourceId": "peer"}], 1)]:
            for data in ({"references": value}, {} if value is None else {"references": value}):
                with self.subTest(data=data):
                    base = SimpleNamespace(tileid="base-tile", data=copy.deepcopy(data))
                    source = SimpleNamespace(tileid="source-tile", data=copy.deepcopy(data))
                    self.ns["Tile"] = SimpleNamespace(objects=SimpleNamespace(
                        filter=lambda **kw: [base] if kw["resourceinstance"] == "base" else [source]))
                    self.merge.get_name_card = lambda tile: ("References", "references")
                    self.merge.get_card_name_by_nodegroupid = lambda ng: "References"
                    self.merge._process_merge_resource_preview = Mock(return_value=(
                        ["source-tile"], [], [], ["peer"] if expected else []))
                    result = self.merge.calculate_which_added_which_removed(
                        "base", ["source"], source_references_id="references")
                    self.assertEqual(result[4]["References"]["base_pre"], expected)

    def test_blank_source_reference_display_is_empty(self):
        for data in ({}, {"references": None}, {"references": []}):
            with self.subTest(data=data):
                datatype = SimpleNamespace(get_tile_data=lambda tile: data,
                                           get_nodevalues=lambda value: value)
                self.assertEqual(self.merge.get_display_values_source_reference(
                    SimpleNamespace(), SimpleNamespace(nodeid="references"), datatype), [])

    def test_sql_reference_counts_ignore_blank_ids(self):
        self.ns["connection"] = MagicMock()
        cursor = self.ns["connection"].cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [(None,), ("",), ("peer",)]
        for method, args in ((self.merge._count_source_references, ("base",)),
                             (self.merge._count_source_references_excluded_tiles, ("base", ["tile"])),
                             (self.merge._count_source_references_tile, ("tile",))):
            with self.subTest(method=method.__name__):
                self.assertEqual(method(*args), (1, ["peer"]))

    def test_nullable_concepts_have_preview_execution_parity(self):
        for base_value, source_value, expected in [
            (None, ["preferred"], ["preferred"]),
            (["preferred"], None, ["preferred"]),
            (None, None, None),
            (["preferred"], ["alternate", "preferred"], ["preferred", "alternate"]),
            ([], ["alternate"], ["alternate"]),
            (None, "preferred", ["preferred"]),
            ("preferred", None, "preferred"),
            ("preferred", ["alternate"], ["preferred", "alternate"]),
        ]:
            for preview in (True, False):
                with self.subTest(base=base_value, source=source_value, preview=preview):
                    base = self.tile("base-tile", base_value)
                    source = self.tile("source-tile", source_value)
                    if preview:
                        self.merge.merge_reference_preview("base", source, base, "sources", ["type"])
                    else:
                        self.merge.merge_reference("base", source, base, ["type"])
                    self.assertEqual(base.data["type"], expected)
        self.merge._resource_x_resource_save.assert_not_called()
        self.merge._resource_x_resource_delete.assert_not_called()

    def test_reference_merge_preserves_scalar_types_and_refuses_conflicts(self):
        cases = [
            ("date", None, "1901-01-01", "1901-01-01"),
            ("concept", "", "concept-A", "concept-A"),
            ("string", None, {"en": {"value": "Note"}}, {"en": {"value": "Note"}}),
            ("boolean", None, False, False),
            ("number", None, 0, 0),
            ("date", "1901-01-01", None, "1901-01-01"),
            ("concept", "concept-A", "concept-A", "concept-A"),
        ]
        conflicts = [
            ("date", "1901-01-01", "1899-05-05"),
            ("concept", "concept-A", "concept-B"),
            ("string", {"en": {"value": "First"}}, {"en": {"value": "Second"}}),
        ]
        for preview in (True, False):
            for datatype, old, new, expected in cases + [(*c, None) for c in conflicts]:
                with self.subTest(preview=preview, datatype=datatype, base=old, source=new):
                    self.setUp()
                    self.merge.get_node = lambda key: SimpleNamespace(
                        datatype="resource-instance-list" if key == "refs" else datatype)
                    base = self.tile("base-tile", old)
                    source = self.tile("source-tile", new)
                    base.data["refs"] = []
                    source.data["refs"] = [{"resourceId": "peer", "resourceXresourceId": "rx"}]
                    before = copy.deepcopy(base.data)
                    def run():
                        if preview:
                            return self.merge.merge_reference_preview("base", source, base, "refs", ["refs", "type"])
                        return self.merge.merge_reference("base", source, base, ["refs", "type"])
                    if expected is None:
                        with self.assertRaisesRegex(ValueError, "Conflicting nonblank"):
                            run()
                        self.assertEqual(base.data, before)
                        self.merge._tile_save.assert_not_called()
                        self.merge._resource_x_resource_save.assert_not_called()
                        self.merge._resource_x_resource_delete.assert_not_called()
                    else:
                        run()
                        self.assertEqual(base.data["type"], expected)
                        self.assertIs(type(base.data["type"]), type(expected))

    def test_reference_metadata_conflicts_are_refused_before_writes(self):
        for field in ("ontologyProperty", "inverseOntologyProperty", "relationship", "inverseRelationship"):
            for base_mode in ("different", "blank", "empty"):
                for preview in (True, False):
                    with self.subTest(field=field, base_mode=base_mode, preview=preview):
                        self.setUp()
                        base_ref = {"resourceId": "peer", "resourceXresourceId": "base-rx",
                                    field: "" if base_mode == "blank" else "base-property"}
                        source_ref = {"resourceId": "peer", "resourceXresourceId": "source-rx",
                                      field: "source-property"}
                        base = self.tile("base-tile", [] if base_mode == "empty" else [base_ref])
                        source = self.tile("source-tile", [base_ref, source_ref] if base_mode == "empty" else [source_ref])
                        # An earlier distinct reference must not be moved before refusal.
                        base.data["earlier"] = []
                        source.data["earlier"] = [{"resourceId": "other", "resourceXresourceId": "other-rx"}]
                        before = copy.deepcopy((base.data, source.data))
                        with self.assertRaisesRegex(ValueError, "conflicting relationship metadata.*peer.*type"):
                            if preview:
                                self.merge.merge_reference_preview("base", source, base, "type", ["earlier", "type"])
                            else:
                                self.merge.merge_reference("base", source, base, ["earlier", "type"])
                        self.assertEqual((base.data, source.data), before)
                        self.merge._tile_save.assert_not_called()
                        self.merge._resource_x_resource_save.assert_not_called()
                        self.merge._resource_x_resource_delete.assert_not_called()

    def test_missing_base_key_accepts_source_reference(self):
        ref = {"resourceId": "external", "resourceXresourceId": "relationship"}
        for preview in (True, False):
            with self.subTest(preview=preview):
                base = self.tile("base-tile", None)
                base.data = {}
                source = self.tile("source-tile", [ref])
                if preview:
                    self.merge.merge_reference_preview("base", source, base, "type", ["type"])
                else:
                    self.merge.merge_reference("base", source, base, ["type"])
                    self.assertEqual(self.relation.resourceinstanceidfrom, "base")
                    self.assertIs(self.relation.tileid, base)
                self.assertEqual(base.data["type"], [ref])

    def test_same_reference_twice_is_transferred_once(self):
        ref = {"resourceId": "external", "resourceXresourceId": "relationship"}
        for preview in (True, False):
            with self.subTest(preview=preview):
                base = self.tile("base-tile", [])
                source = self.tile("source-tile", [ref, ref])
                if preview:
                    self.merge.merge_reference_preview("base", source, base, "type", ["type"])
                else:
                    self.merge.merge_reference("base", source, base, ["type"])
                self.assertEqual(base.data["type"], [ref])

    def test_distinct_child_reference_moves_to_matching_parent(self):
        parent = self.tile("source-parent", {"en": "matched"})
        base_parent = self.tile("base-parent", {"en": "matched"})
        child = self.tile("source-child", [{"resourceId": "external", "resourceXresourceId": "relationship"}])
        child.parenttile = parent
        self.ns["Tile"] = SimpleNamespace(objects=SimpleNamespace(
            filter=lambda **kw: Query([parent]), get=lambda **kw: child))
        self.merge.check_information([base_parent], parent, ["type"], "base", True,
                                     childtileid=child.tileid, matching_child=[], childKeys=["type"])
        self.assertEqual(child.resourceinstance, "base")
        self.assertIs(child.parenttile, base_parent)
        self.assertEqual(self.relation.resourceinstanceidfrom, "base")
        self.merge._resource_x_resource_delete.assert_not_called()

    def test_excluded_tile_is_not_processed(self):
        tile = self.tile("excluded", ["keep"])
        self.ns["Tile"] = SimpleNamespace(objects=SimpleNamespace(filter=lambda **kw: Query([tile])))
        self.ns["log_event_details"] = Mock()
        self.merge.loadid = "load"
        self.merge._process_merge_tile = Mock()
        self.merge._process_merge_resource("source", "base", [], ["excluded"])
        self.merge._process_merge_tile.assert_not_called()
        self.assertEqual(tile.resourceinstance, "source")

    def test_matched_non_label_reference_with_blank_base(self):
        ref = {"resourceId": "external", "resourceXresourceId": "relationship"}
        for preview in (True, False):
            with self.subTest(preview=preview):
                base = self.tile("base-tile", None)
                source = self.tile("source-tile", [ref])
                self.ns["connection"] = MagicMock()
                self.ns["connection"].cursor.return_value.__enter__.return_value.fetchall.return_value = [("resource-instance-list",)]
                self.ns["Tile"] = SimpleNamespace(objects=SimpleNamespace(
                    filter=lambda **kw: Query([t for t in [base, source] if t.tileid == kw.get("tileid")])))
                self.ns["ResourceXResource"].objects.filter = lambda **kw: [self.relation] if "resourcexid" in kw else []
                if preview:
                    self.merge.check_for_same_information_preview(source, [base], ["type"], "type", baseId="base")
                else:
                    self.merge.check_for_same_information(source, [base], ["type"], baseId="base")
                    self.assertEqual(self.relation.resourceinstanceidfrom, "base")
                    self.assertIs(self.relation.tileid, base)
                self.assertEqual(base.data["type"], [ref])


class SharedGraphTests(unittest.TestCase):
    def test_tiles_kept_together_share_one_graph_per_graph_id(self):
        ns = load_merge_methods()
        merge = ns["Resourcesmerge"].__new__(ns["Resourcesmerge"])
        person = [SimpleNamespace(serialized_graph={"graphid": "person", "nodes": [1]}) for _ in range(3)]
        group = SimpleNamespace(serialized_graph={"graphid": "group", "nodes": [2]})
        missing = SimpleNamespace(serialized_graph=None)
        tiles = merge._share_graph([*person, group, missing])
        self.assertEqual(tiles, [*person, group, missing])
        self.assertTrue(all(t.serialized_graph is person[0].serialized_graph for t in person))
        self.assertEqual(group.serialized_graph, {"graphid": "group", "nodes": [2]})
        self.assertIsNone(missing.serialized_graph)
        # Later calls in the same merge reuse the graph already kept.
        later = merge._share_graph([SimpleNamespace(serialized_graph={"graphid": "person", "nodes": [1]})])
        self.assertIs(later[0].serialized_graph, person[0].serialized_graph)

    def test_query_tiles_share_the_graph_as_each_is_built(self):
        # A queryset builds every Tile before its first; each copy must go before the next is built.
        ns = load_merge_methods()
        merge = ns["Resourcesmerge"].__new__(ns["Resourcesmerge"])
        built = []

        class Rows:
            def __iter__(self):
                raise AssertionError("iterating the queryset builds every Tile first")

            def iterator(self):
                for i in range(3):
                    if built:
                        assert built[-1].serialized_graph is built[0].serialized_graph
                    built.append(SimpleNamespace(serialized_graph={"graphid": "group", "nodes": [i]}))
                    yield built[-1]

        self.assertEqual(merge._share_graph(Rows()), built)
        self.assertEqual(len({id(t.serialized_graph) for t in built}), 1)


class UriMergeTests(unittest.TestCase):
    """Production merge/reverse methods with an in-memory ORM boundary."""
    uri = "https://example.org/shared"

    def setUp(self):
        self.ns = load_merge_methods()
        self.merge = self.ns["Resourcesmerge"].__new__(self.ns["Resourcesmerge"])
        self.merge.nodegroups = {}
        self.merge.datatype_factory = LIST_DATATYPE_FACTORY
        self.merge._uri_tile_replacements = {}
        self.merge.loadid = "test-load"
        self.tiles = {}
        self.relations = {}
        self.logs = []
        self.ns["logger"] = Mock()
        self.ns["log_event_details"] = Mock()
        self.ns["Resource"] = SimpleNamespace(objects=SimpleNamespace(get=lambda **kw: kw["pk"]))
        self.ns["NodeGroup"] = SimpleNamespace(objects=SimpleNamespace(
            get=lambda **kw: SimpleNamespace(nodegroupid=kw["nodegroupid"], cardinality="n")))
        self.merge.get_node = lambda key: SimpleNamespace(name=key, datatype=(
            "url" if key == "uri" else "concept-list" if key == "types" else
            "resource-instance-list" if key in ("refs", "location", "reference") else "string"))
        self.ns["Tile"] = SimpleNamespace(objects=SimpleNamespace(filter=self.filter_tiles, get=self.get_tile))
        self.ns["models"] = SimpleNamespace(TileModel=SimpleNamespace(objects=SimpleNamespace(filter=self.filter_tiles)))
        self.ns["ResourceXResource"] = SimpleNamespace(objects=SimpleNamespace(filter=self.filter_relations))
        self.merge._tile_save = lambda tile: self.save("tile", tile.tileid, tile)
        self.merge._tile_delete = self.delete_tile
        self.merge._resource_x_resource_save = lambda rel: self.save("relation", rel.resourcexid, rel)
        self.merge._resource_x_resource_delete = Mock(side_effect=AssertionError("Unexpected relationship deletion"))
        self.ns["connection"] = MagicMock()
        self.ns["connection"].cursor.return_value.__enter__.return_value.fetchall.return_value = [("url",)]
        self.ns["serializers"] = SimpleNamespace(deserialize=self.deserialize)
        # Tuple snapshots stand in for Django serialization in this fixture.
        self.merge._reverse_snapshot = lambda log, obj=None: log.oldvalue
        changes = MagicMock()
        changes.order_by.return_value.all.side_effect = lambda: list(reversed(self.logs))
        self.ns["EditLog"] = SimpleNamespace(objects=SimpleNamespace(filter=lambda **kw: changes))

    def add_tile(self, id, owner, *, url=None, label="", group="exact-match", parent=None, data=None):
        tile = FakeTile(tileid=id, resourceinstance=owner, parenttile=parent,
                               nodegroup=SimpleNamespace(nodegroupid=group, cardinality="n"),
                               sortorder=0, provisionaledits=None,
                               data=copy.deepcopy(data if data is not None else {
                                   "uri": {"url": url if url is not None else self.uri, "url_label": label}}))
        self.tiles[id] = copy.deepcopy(tile)
        return tile

    def get_tile(self, **kwargs):
        tile = copy.deepcopy(self.tiles[kwargs.get("pk", kwargs.get("tileid"))])
        if tile.parenttile and tile.parenttile.tileid in self.tiles:
            tile.parenttile = self.get_tile(pk=tile.parenttile.tileid)
        return tile

    def filter_tiles(self, **kwargs):
        result = []
        for key in self.tiles:
            tile = self.get_tile(pk=key)
            fields = {"parenttile_id": tile.parenttile.tileid if tile.parenttile else None}
            if all((fields[name] if name in fields else getattr(tile, name)) == value
                   for name, value in kwargs.items()):
                result.append(tile)
        return Query(result)

    def filter_relations(self, **kwargs):
        return Query([copy.deepcopy(rel) for rel in self.relations.values()
                      if all(getattr(rel, key) == value for key, value in kwargs.items())])

    def save(self, kind, key, obj):
        store = self.tiles if kind == "tile" else self.relations
        self.logs.append(SimpleNamespace(edittype="tile edit" if kind == "tile" else "resourcexresource edit",
                                         oldvalue=(kind, key, copy.deepcopy(store[key]))))
        store[key] = copy.deepcopy(obj)

    def delete_tile(self, tile):
        self.logs.append(SimpleNamespace(edittype="tile delete", oldvalue=("tile", tile.tileid, copy.deepcopy(self.tiles[tile.tileid]))))
        pending = [tile.tileid]
        while pending:
            key = pending.pop()
            pending.extend(t.tileid for t in self.tiles.values()
                           if t.parenttile and t.parenttile.tileid == key)
            self.tiles.pop(key, None)
            for relid, rel in list(self.relations.items()):
                if rel.tileid == key:
                    del self.relations[relid]

    def deserialize(self, fmt, payload):
        kind, key, obj = payload
        store = self.tiles if kind == "tile" else self.relations
        return [SimpleNamespace(object=obj, save=lambda: store.update({key: copy.deepcopy(obj)}))]

    def snapshot(self):
        return ({key: {"data": copy.deepcopy(t.data), "owner": t.resourceinstance,
                      "parent": t.parenttile.tileid if t.parenttile else None,
                      "group": t.nodegroup.nodegroupid, "sortorder": t.sortorder,
                      "provisionaledits": copy.deepcopy(t.provisionaledits)}
                 for key, t in self.tiles.items()}, copy.deepcopy(self.relations))

    def cleanup(self, *owners):
        for owner in owners:
            for tile in self.filter_tiles(resourceinstance=owner):
                tile.data = {}
                self.merge._tile_save(tile)
            for tile in self.filter_tiles(resourceinstance=owner):
                if tile.tileid in self.tiles:
                    self.merge._tile_delete(tile)

    def execute(self, *owners):
        self.merge._uri_tile_replacements = {}
        base_tiles = self.filter_tiles(resourceinstance="base")
        for owner in owners:
            self.merge._process_merge_resource(owner, "base", base_tiles)
        self.cleanup(*owners)

    def preview(self, *owners, excluded=None):
        self.merge._uri_tile_replacements = {}
        base_tiles = self.filter_tiles(resourceinstance="base")
        added = []
        for owner in owners:
            result = self.merge._process_merge_resource_preview(owner, "base", base_tiles, "references", excluded)
            added.extend(result[0])
        return added

    def test_duplicate_uri_is_merged_in_preview_without_writes(self):
        self.add_tile("base-uri", "base")
        self.add_tile("source-uri", "source")
        baseline = self.snapshot()
        self.assertNotIn("source-uri", self.preview("source"))
        self.assertEqual(self.snapshot(), baseline)
        self.assertEqual(self.logs, [])

    def test_duplicate_uri_and_labels_are_restored_by_native_replay(self):
        self.add_tile("base-uri", "base", label="")
        self.add_tile("source-uri", "source", label="External identifier")
        baseline = self.snapshot()
        self.execute("source")
        self.assertEqual(set(self.tiles), {"base-uri"})
        self.assertEqual(self.tiles["base-uri"].data["uri"]["url_label"], "External identifier")
        self.assertGreater(self.merge.reverse_edit_log_entries("test-load"), 0)
        self.assertEqual(self.snapshot(), baseline)

    def test_conflicting_labels_or_metadata_are_preserved(self):
        for conflict in ("label", "metadata", "provisionaledits"):
            with self.subTest(conflict=conflict):
                self.setUp()
                self.add_tile("base-uri", "base", label="Base label")
                source = self.add_tile("source-uri", "source", label="Base label")
                if conflict == "label":
                    self.tiles[source.tileid].data["uri"]["url_label"] = "Source label"
                elif conflict == "metadata":
                    self.tiles[source.tileid].data["annotation"] = "Keep this note"
                else:
                    self.tiles[source.tileid].provisionaledits = {"editor": "pending"}
                baseline = self.snapshot()
                self.assertIn("source-uri", self.preview("source"))
                self.execute("source")
                self.assertEqual(set(self.tiles), {"base-uri", "source-uri"})
                self.merge.reverse_edit_log_entries("test-load")
                self.assertEqual(self.snapshot(), baseline)

    def test_distinct_uris_and_uri_spellings_remain_distinct(self):
        for uri in (self.uri + "/", self.uri + "#fragment", self.uri.replace("https:", "http:")):
            with self.subTest(uri=uri):
                self.setUp()
                self.add_tile("base-uri", "base")
                self.add_tile("source-uri", "source", url=uri)
                self.assertIn("source-uri", self.preview("source"))
                self.execute("source")
                self.assertEqual(set(self.tiles), {"base-uri", "source-uri"})

    def test_same_uri_in_another_field_is_preserved(self):
        self.add_tile("base-uri", "base")
        self.add_tile("source-uri", "source", group="digital-reference")
        self.assertIn("source-uri", self.preview("source"))
        self.execute("source")
        self.assertEqual(set(self.tiles), {"base-uri", "source-uri"})

    def test_non_url_datatype_is_not_deduplicated(self):
        self.merge.get_node = lambda key: SimpleNamespace(datatype="string")
        self.add_tile("base-uri", "base")
        self.add_tile("source-uri", "source")
        self.assertIn("source-uri", self.preview("source"))
        self.execute("source")
        self.assertEqual(set(self.tiles), {"base-uri", "source-uri"})

    def test_same_uri_in_distinct_parent_contexts_is_preserved(self):
        base_parent = self.add_tile("base-parent", "base", group="context", data={"name": {"en": "A"}})
        source_parent = self.add_tile("source-parent", "source", group="context", data={"name": {"en": "B"}})
        self.add_tile("base-uri", "base", parent=base_parent)
        self.add_tile("source-uri", "source", parent=source_parent)
        self.assertIn("source-uri", self.preview("source"))
        self.execute("source")
        self.assertIn("source-uri", self.tiles)
        self.assertEqual(self.tiles["source-uri"].parenttile.tileid, "source-parent")

    def test_multiple_sources_and_repeated_source_uris_keep_one_entry(self):
        self.add_tile("first-uri", "first")
        self.add_tile("second-uri", "first")
        self.add_tile("third-uri", "second")
        baseline = self.snapshot()
        self.assertEqual(self.preview("first", "second"), ["first-uri"])
        self.execute("first", "second")
        self.assertEqual(set(self.tiles), {"first-uri"})
        self.merge.reverse_edit_log_entries("test-load")
        self.assertEqual(self.snapshot(), baseline)

    def test_duplicate_parent_preserves_children_relationships_and_undo(self):
        self.add_tile("base-uri", "base", label="")
        parent = self.add_tile("source-uri", "source", label="External identifier")
        child = self.add_tile("child", "source", group="child", parent=parent,
                              data={"reference": [{"resourceId": "external", "resourceXresourceId": "relationship"}]})
        self.add_tile("grandchild", "source", group="grandchild", parent=child, data={"note": {"en": "Keep"}})
        self.relations["relationship"] = SimpleNamespace(resourcexid="relationship", resourceinstanceidfrom="source", tileid="child")
        baseline = self.snapshot()
        self.assertEqual(self.preview("source"), ["child", "grandchild"])
        self.execute("source")
        self.assertEqual(set(self.tiles), {"base-uri", "child", "grandchild"})
        self.assertEqual(self.tiles["child"].parenttile.tileid, "base-uri")
        self.assertEqual(self.tiles["grandchild"].parenttile.tileid, "child")
        self.assertEqual(self.relations["relationship"].resourceinstanceidfrom, "base")
        self.assertEqual(self.relations["relationship"].tileid, "child")
        self.merge.reverse_edit_log_entries("test-load")
        self.assertEqual(self.snapshot(), baseline)

    def test_excluded_uri_does_not_fill_base_label(self):
        self.add_tile("base-uri", "base", label="")
        self.add_tile("source-uri", "source", label="Source label")
        baseline = self.snapshot()
        self.assertEqual(self.preview("source", excluded=["source-uri"]), [])
        self.merge._process_merge_resource("source", "base", self.filter_tiles(resourceinstance="base"), ["source-uri"])
        self.assertEqual(self.snapshot(), baseline)
        self.assertEqual(self.logs, [])

    def test_children_before_duplicate_uri_parent_are_not_cascade_deleted(self):
        self.add_tile("base-uri", "base", label="")
        self.add_tile("different-base-uri", "base", url="https://example.org/other", label="Other")
        parent = self.add_tile("source-uri", "source", label="External identifier")
        self.add_tile("child", "source", group="child", parent=parent, data={"note": {"en": "Keep"}})
        self.tiles["source-uri"] = self.tiles.pop("source-uri")
        baseline = self.snapshot()
        self.assertEqual(self.preview("source"), ["child"])
        self.execute("source")
        self.assertEqual(set(self.tiles), {"base-uri", "different-base-uri", "child"})
        self.assertEqual(self.tiles["child"].parenttile.tileid, "base-uri")
        self.merge.reverse_edit_log_entries("test-load")
        self.assertEqual(self.snapshot(), baseline)

    def test_parent_order_rejects_cycles(self):
        left = FakeTile(tileid="left", parenttile=None)
        right = FakeTile(tileid="right", parenttile=left)
        left.parenttile = right
        with self.assertRaisesRegex(ValueError, "cyclic parents"):
            self.merge._order_tiles_parent_first([left, right])

    def test_matching_and_source_blank_labels_preserve_base_and_undo(self):
        for base_label, source_label in [("", ""), ("Base", ""), ("Same", "Same")]:
            with self.subTest(base_label=base_label, source_label=source_label):
                self.setUp()
                self.add_tile("base-uri", "base", label=base_label)
                self.add_tile("source-uri", "source", label=source_label)
                baseline = self.snapshot()
                self.assertEqual(self.preview("source"), [])
                self.execute("source")
                self.assertEqual(set(self.tiles), {"base-uri"})
                self.assertEqual(self.tiles["base-uri"].data["uri"]["url_label"], base_label)
                self.merge.reverse_edit_log_entries("test-load")
                self.assertEqual(self.snapshot(), baseline)

    def test_url_tile_with_its_own_relationship_is_preserved(self):
        self.add_tile("base-uri", "base")
        self.add_tile("source-uri", "source")
        self.relations["relationship"] = SimpleNamespace(resourcexid="relationship", resourceinstanceidfrom="source", tileid="source-uri")
        baseline = self.snapshot()
        self.assertEqual(self.preview("source"), ["source-uri"])
        self.execute("source")
        self.assertEqual(set(self.tiles), {"base-uri", "source-uri"})
        self.assertEqual(self.relations["relationship"].resourceinstanceidfrom, "base")
        self.merge.reverse_edit_log_entries("test-load")
        self.assertEqual(self.snapshot(), baseline)

    def test_uri_under_equivalent_parents_is_merged_and_restored(self):
        base_parent = self.add_tile("base-parent", "base", group="context", data={"name": {"en": "Same"}})
        source_parent = self.add_tile("source-parent", "source", group="context", data={"name": {"en": "Same"}})
        self.add_tile("base-uri", "base", parent=base_parent)
        self.add_tile("source-uri", "source", parent=source_parent)
        baseline = self.snapshot()
        self.assertNotIn("source-uri", self.preview("source"))
        self.execute("source")
        self.assertEqual(set(self.tiles), {"base-parent", "base-uri"})
        self.merge.reverse_edit_log_entries("test-load")
        self.assertEqual(self.snapshot(), baseline)

    def test_two_equivalent_base_uris_do_not_make_child_parent_ambiguous(self):
        self.add_tile("base-uri", "base")
        self.add_tile("second-base-uri", "base")
        parent = self.add_tile("source-uri", "source")
        self.add_tile("child", "source", group="child", parent=parent, data={"note": {"en": "Keep"}})
        baseline = self.snapshot()
        self.assertEqual(self.preview("source"), ["child"])
        self.execute("source")
        self.assertEqual(set(self.tiles), {"base-uri", "second-base-uri", "child"})
        self.assertEqual(self.tiles["child"].parenttile.tileid, "base-uri")
        self.merge.reverse_edit_log_entries("test-load")
        self.assertEqual(self.snapshot(), baseline)

    def test_nested_rejected_uri_matches_keep_valid_tiles_and_metadata(self):
        for conflict in ("label", "metadata", "provisionaledits", "blank"):
            with self.subTest(conflict=conflict):
                self.setUp()
                base_parent = self.add_tile("base-parent", "base", group="context", data={"name": {"en": "Same"}})
                source_parent = self.add_tile("source-parent", "source", group="context", data={"name": {"en": "Same"}})
                self.add_tile("base-uri", "base", parent=base_parent, label="Base label")
                source = self.add_tile("source-uri", "source", parent=source_parent, label="Base label")
                if conflict == "label":
                    self.tiles[source.tileid].data["uri"]["url_label"] = "Source label"
                elif conflict == "metadata":
                    self.tiles[source.tileid].data["annotation"] = "Keep this note"
                elif conflict == "provisionaledits":
                    self.tiles[source.tileid].provisionaledits = {"editor": "pending"}
                else:
                    self.tiles[source.tileid].data["uri"] = {}
                baseline = self.snapshot()
                added = self.preview("source")
                self.execute("source")
                with self.subTest(stage="preview"):
                    self.assertIn("source-uri", added)
                with self.subTest(stage="execution"):
                    self.assertIn("source-uri", self.tiles)
                    self.assertEqual(self.tiles["source-uri"].data, baseline[0]["source-uri"]["data"])
                    self.assertEqual(self.tiles["source-uri"].provisionaledits, baseline[0]["source-uri"]["provisionaledits"])
                    self.assertIsInstance(self.tiles["base-uri"].data["uri"], dict)
                self.merge.reverse_edit_log_entries("test-load")
                self.assertEqual(self.snapshot(), baseline)

    def test_uri_children_of_a_provisional_parent_keep_their_context(self):
        base_parent = self.add_tile("base-parent", "base")
        source_parent = self.add_tile("source-parent", "source")
        self.tiles["source-parent"].provisionaledits = {"editor": "pending"}
        self.add_tile("base-child-uri", "base", parent=base_parent, group="child-uri", url=self.uri + "/child")
        self.add_tile("source-child-uri", "source", parent=source_parent, group="child-uri", url=self.uri + "/child")
        baseline = self.snapshot()
        self.assertIn("source-child-uri", self.preview("source"))
        self.execute("source")
        self.assertEqual(set(self.tiles), set(baseline[0]))
        self.assertEqual(self.tiles["source-child-uri"].parenttile.tileid, "source-parent")
        self.merge.reverse_edit_log_entries("test-load")
        self.assertEqual(self.snapshot(), baseline)

class FakeResourceQuery:
    """Resource.objects.filter(...) for the reindex: yields resources lazily from iterator()."""
    def __init__(self, resources):
        self.resources = resources
        self.chunk_sizes = []

    def select_related(self, *fields):
        return self

    def prefetch_related(self, *lookups):
        return self

    def iterator(self, chunk_size):
        self.chunk_sizes.append(chunk_size)
        yield from self.resources


class FakeEditLogs:
    def __init__(self, logs):
        self.logs = logs

    def filter(self, transactionid, edittype=None):
        return FakeLogRows(log for log in self.logs if edittype in (None, log.edittype))


class FakeLogRows(list):
    def values_list(self, field, flat=False):
        return FakeLogRows(getattr(row, field) for row in self)

    def distinct(self):
        return FakeLogRows(dict.fromkeys(self))


class IndexLifecycleTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime
        from contextlib import contextmanager
        self.ns = load_merge_methods()
        self.merge = self.ns["Resourcesmerge"].__new__(self.ns["Resourcesmerge"])
        self.merge.loadid = "test-load"
        self.merge.user = SimpleNamespace(username="tester")
        self.merge.datatype_factory = Mock()
        self.merge.datatype_factory.get_instance.side_effect = lambda datatype: Mock(
            collects_multiple_values=Mock(return_value=datatype in LIST_DATATYPES))
        self.calls = []
        self.resources = {}
        self.deleter = Mock()
        self.deleter.delete_index.side_effect = lambda **kw: self.calls.append(("delete", kw["resourceinstanceid"]))
        # The published graph lacks "hidden-node"; the full node table has it.
        self.published_graph = {"nodes": [{"nodeid": "name-node", "datatype": "string"}]}
        self.node_table = [("name-node", "string"), ("hidden-node", "string")]
        self.published_fetches = []
        for rid in ("base", "peer", "source"):
            self.resources[rid] = self.make_resource(rid)
        self.resource_model = Mock(return_value=self.deleter)
        self.resource_model.objects.get.side_effect = lambda **kw: self.resources[kw["pk"]]
        self.resource_model.objects.filter.side_effect = lambda **kw: FakeResourceQuery(
            [self.resources[rid] for rid in kw["pk__in"] if rid in self.resources])
        self.bulk_requests = []
        self.ns.update(Resource=self.resource_model, connection=MagicMock(), transaction=MagicMock(),
                       logger=Mock(), datetime=datetime, RXR_TO_FIELD="resourceinstanceidto",
                       index_resources_by_transaction=Mock(), se=Mock(),
                       RESOURCES_INDEX="resources", TERMS_INDEX="terms", log_event_details=Mock(),
                       Node=SimpleNamespace(objects=SimpleNamespace(values_list=lambda *f: list(self.node_table))),
                       models=SimpleNamespace(FunctionXGraph=SimpleNamespace(objects=MagicMock())),
                       Prefetch=Mock(), settings=SimpleNamespace(ELASTICSEARCH_CUSTOM_INDEXES=[]),
                       import_class_from_string=Mock(), INDEX_CHUNK_SIZE=250,
                       index_resource=Mock(), task_management=Mock(),
                       es_bulk=Mock(side_effect=lambda es, actions: self.bulk_requests.append(list(actions))))
        self.ns["se"].create_bulk_item.side_effect = lambda index, id, data: (index, id)
        self.atomic_depth = 0
        @contextmanager
        def atomic():
            self.atomic_depth += 1
            try:
                yield
            finally:
                self.atomic_depth -= 1
        self.ns["transaction"].atomic.side_effect = atomic
        self.ns["se"].refresh.side_effect = lambda **kw: self.calls.append(("refresh", kw["index"]))
        self.logs = [SimpleNamespace(resourceinstanceid="base", edittype="tile edit", oldvalue="base tile"),
                     SimpleNamespace(resourceinstanceid="peer", edittype="tile edit", oldvalue="peer tile"),
                     SimpleNamespace(resourceinstanceid=None, edittype="delete", oldvalue="source snapshot")]
        self.ns["EditLog"] = SimpleNamespace(objects=FakeEditLogs(self.logs))
        self.merge._deserialize_models = Mock(return_value=[SimpleNamespace(pk="source")])
        self.merge.reverse_edit_log_entries = Mock(side_effect=lambda loadid: self.calls.append(("restore", loadid)) or 7)

    def make_resource(self, rid, graph_id="person-graph"):
        resource = Mock(pk=rid, graph_id=graph_id, prefetched_tiles=[])
        # select_related gives every resource its own Graph instance.
        resource.graph.get_published_graph.side_effect = lambda: (
            self.published_fetches.append(graph_id) or SimpleNamespace(serialized_graph=self.published_graph))

        def documents(rid=rid, **kwargs):
            # Like core: a tile value whose node is missing from node_datatypes raises KeyError.
            kwargs["node_datatypes"]["hidden-node"]
            self.calls.append(("index", rid))
            return {"resourceinstanceid": rid, "tiles": []}, [{"_id": rid+"-current-term", "_source": {}}]
        resource.get_documents_to_index.side_effect = documents
        resource.save_descriptors.side_effect = lambda rid=rid: self.calls.append(("descriptors", rid))
        return resource

    def prepare_merge(self):
        self.resources.pop("source")
        self.merge._validate_incoming_references = Mock()
        self.ns["models"].TileModel = SimpleNamespace(objects=Mock())
        self.ns["models"].TileModel.objects.filter.return_value.values_list.return_value = []
        self.ns["models"].TileModel.objects.filter.return_value.select_related.return_value = []
        self.ns["Tile"] = SimpleNamespace(objects=SimpleNamespace(filter=lambda **kw: []))
        self.ns["ResourceXResource"] = SimpleNamespace(objects=SimpleNamespace(filter=lambda **kw: []))
        self.ns["GeoJSONGeometry"] = Mock()
        self.event = SimpleNamespace(status="running", load_details={}, successful=None,
                                     save=Mock(), refresh_from_db=Mock())
        self.ns["LoadEvent"] = SimpleNamespace(objects=SimpleNamespace(get=lambda **kw: self.event))
        self.merge._get_tiles_info = Mock(return_value=([], "0"))
        self.merge._count_related_resources = Mock(return_value=(0, []))
        self.merge._count_source_references = Mock(return_value=(0, []))
        self.merge._count_source_references_excluded_tiles = Mock(return_value=(0, []))
        self.merge.calculate_number_of_tiles_per_nodegroup_baseresource = Mock(return_value=({}, None))
        self.merge.build_dict_merge_resources_tiles_per_nodegroup = Mock(return_value=({}, {}, None))
        self.merge.calculate_number_added_deleted_merge_resource = Mock(return_value={})
        self.merge._process_merge_resource = Mock()
        self.merge._resource_delete = Mock()
        self.merge.get_tiles_value = Mock()
        self.merge.update_tile_status = Mock(return_value=[])
        self.merge._build_change_summary = Mock(return_value={})
        self.resource_model.objects.get.side_effect = None

    def test_merge_removes_deleted_source_document_and_terms_before_success(self):
        self.prepare_merge()
        result = self.merge.run_load_task("user", "test-load", "base", ["source"])
        self.assertTrue(result["success"])
        self.deleter.delete_index.assert_called_once_with(resourceinstanceid="source")
        self.assertNotIn(("index", "source"), self.calls)
        source_delete = self.calls.index(("delete", "source"))
        self.assertTrue(all(self.calls.index(("index", rid)) < source_delete for rid in ("base", "peer")))
        self.assertIn(("refresh", "resources,terms"), self.calls[:source_delete])
        self.assertEqual(self.calls[-1], ("refresh", "resources,terms"))
        self.assertEqual(self.event.status, "indexed")
        self.resource_model.objects.filter.assert_called_once_with(pk__in=["base", "peer", "source"])

    def test_merge_and_undo_refresh_geometry_inside_transaction_before_indexing(self):
        for undo in (False, True):
            with self.subTest(undo=undo):
                self.setUp()
                self.prepare_merge()
                depths = []
                cursor = self.ns["connection"].cursor.return_value.__enter__.return_value
                def execute(sql, params):
                    if "refresh_tile_geojson_geometries" in sql:
                        depths.append(self.atomic_depth)
                        self.assertEqual(params, ("test-load",))
                        self.assertIn("geojson-feature-collection", sql)
                        self.assertIn("edit_log", sql)
                        self.assertFalse(any(op == "index" for op, _ in self.calls))
                cursor.execute.side_effect = execute
                if undo:
                    self.merge.reverse_load("test-load")
                else:
                    self.assertTrue(self.merge.run_load_task("user", "test-load", "base", ["source"])["success"])
                self.assertEqual(depths, [1])

    def test_undo_reindexes_restored_empty_source_and_related_owner(self):
        self.merge.reverse_load("test-load")
        cursor = self.ns["connection"].cursor.return_value.__enter__.return_value
        self.assertIn("error_message = ''", cursor.execute.call_args_list[-1].args[0])
        self.assertEqual(self.calls[0], ("restore", "test-load"))
        self.deleter.delete_index.assert_not_called()
        self.assertEqual({rid for operation, rid in self.calls if operation == "index"}, {"base", "source", "peer"})
        self.assertEqual(self.calls[-1], ("refresh", "resources,terms"))
        for resource in self.resources.values():
            resource.save_descriptors.assert_called_once()
            resource.get_documents_to_index.assert_called_once()
            # No per-resource graph copy and no single-resource index path.
            resource.load_tiles.assert_not_called()
            resource.index.assert_not_called()
            resource.get_serialized_graph.assert_not_called()
        self.merge._deserialize_models.assert_called_once_with("source snapshot")

    def test_rebuild_failure_does_not_delete_existing_documents_or_terms(self):
        for failing_resource in ("base", "peer"):
            with self.subTest(failing_resource=failing_resource):
                self.setUp()
                self.prepare_merge()
                self.resources[failing_resource].get_documents_to_index.side_effect = RuntimeError("index unavailable")
                result = self.merge.run_load_task("user", "test-load", "base", ["source"])
                self.assertFalse(result["success"])
                self.assertEqual(self.event.status, "unindexed")
                self.deleter.delete_index.assert_not_called()
                self.ns["se"].delete.assert_not_called()

    def test_stale_term_cleanup_excludes_current_terms_and_unrelated_resources(self):
        self.merge._refresh_resource_indexes("test-load")
        deletes = self.ns["se"].delete.call_args_list
        self.assertEqual(len(deletes), 3)
        for call in deletes:
            self.assertEqual(call.kwargs["index"], "terms")
            query = call.kwargs["query"]["query"]["bool"]
            rid = query["filter"][0]["term"]["resourceinstanceid"]
            self.assertIn(rid, self.resources)
            self.assertEqual(query["must_not"], [{"ids": {"values": [rid+"-current-term"]}}])
            self.resources[rid].get_documents_to_index.assert_called_once_with(
                fetchTiles=False, datatype_factory=self.merge.datatype_factory,
                node_datatypes={"name-node": "string", "hidden-node": "string"})

    def test_custom_indexes_are_queued_only_when_configured_and_celery_runs(self):
        slow = {"module": "slow.Index", "name": "slow", "should_update_asynchronously": True}
        inline = {"module": "inline.Index", "name": "inline"}
        for celery_running in (True, False):
            with self.subTest(celery_running=celery_running):
                self.setUp()
                self.ns["settings"].ELASTICSEARCH_CUSTOM_INDEXES = [slow, inline]
                available = self.ns["task_management"].check_if_celery_available
                available.return_value = celery_running
                indexes = {}
                def load(module):
                    indexes[module] = Mock()
                    indexes[module].return_value.get_documents_to_index.return_value = ({}, "id")
                    return indexes[module]
                self.ns["import_class_from_string"].side_effect = load
                self.resources["base"].get_documents_to_index.side_effect = lambda **kw: (
                    {"resourceinstanceid": "base", "tiles": [SimpleNamespace(pk="tile")]}, [])
                self.merge._index_resources(["base"])
                available.assert_called_once_with()
                indexes["inline.Index"].return_value.index_document.assert_called_once_with(document={}, id="id")
                queue = self.ns["index_resource"].apply_async
                if celery_running:
                    queue.assert_called_once_with(["slow.Index", "slow", "base", ["tile"]])
                    self.assertNotIn("slow.Index", indexes)
                else:
                    queue.assert_not_called()
                    indexes["slow.Index"].return_value.index_document.assert_called_once_with(document={}, id="id")

    def test_celery_is_not_checked_without_asynchronous_custom_indexes(self):
        self.merge._index_resources(["base"])
        self.ns["task_management"].check_if_celery_available.assert_not_called()
        self.ns["index_resource"].apply_async.assert_not_called()

    def test_node_missing_from_published_graph_still_indexes(self):
        # A tile value for a node the published graph lacks raised KeyError in Resource.index().
        self.prepare_merge()
        result = self.merge.run_load_task("user", "test-load", "base", ["source"])
        self.assertTrue(result["success"])
        self.assertEqual(self.event.status, "indexed")
        for rid in ("base", "peer"):
            self.resources[rid].index.assert_not_called()
            self.assertEqual(self.resources[rid].get_documents_to_index.call_args.kwargs["node_datatypes"],
                             {"name-node": "string", "hidden-node": "string"})

    def test_one_published_graph_is_shared_per_graph_id(self):
        self.resources["other"] = self.make_resource("other", graph_id="group-graph")
        self.logs.append(SimpleNamespace(resourceinstanceid="other", edittype="tile edit", oldvalue=""))
        self.merge._refresh_resource_indexes("test-load")
        self.assertEqual(sorted(self.published_fetches), ["group-graph", "person-graph"])
        graphs = [r.set_serialized_graph.call_args.args[0] for r in self.resources.values()]
        self.assertTrue(all(graph is self.published_graph for graph in graphs))
        for resource in self.resources.values():
            resource.get_serialized_graph.assert_not_called()
            self.assertIs(resource.tiles, resource.prefetched_tiles)

    def test_resources_are_indexed_in_chunks_and_released_between_them(self):
        import gc
        import weakref
        self.ns["INDEX_CHUNK_SIZE"] = 2
        ids = [f"r{n}" for n in range(5)]
        self.logs[:] = [SimpleNamespace(resourceinstanceid=rid, edittype="tile edit", oldvalue="") for rid in ids]
        built, alive_at_chunk_start, queries = {}, [], []
        test = self

        class Built:
            """A plain object, so only the code under test can keep it alive."""
            def __init__(self, rid):
                self.pk, self.graph_id, self.prefetched_tiles = rid, "person-graph", []
                self.graph = SimpleNamespace(descriptor_function=[], get_published_graph=lambda: SimpleNamespace(
                    serialized_graph=test.published_graph))
            def set_node_datatypes(self, value): self.node_datatypes = value
            def set_serialized_graph(self, value): self.serialized_graph = value
            def save_descriptors(self): pass
            def get_documents_to_index(self, **kw):
                return {"resourceinstanceid": self.pk, "tiles": []}, [{"_id": self.pk+"-term", "_source": {}}]

        class Query(FakeResourceQuery):
            def iterator(self, chunk_size):
                self.chunk_sizes.append(chunk_size)
                for position, rid in enumerate(self.resources):
                    if position == 1:
                        # Only the resource the loop still holds may be alive: none from an
                        # earlier chunk, and no instance cached by the queryset.
                        gc.collect()
                        alive_at_chunk_start.append(sorted(r for r, ref in built.items() if ref() is not None))
                    resource = Built(rid)
                    built[rid] = weakref.ref(resource)
                    yield resource
                    del resource

        def filter(**kw):
            queries.append(Query(kw["pk__in"]))
            return queries[-1]
        self.resource_model.objects.filter.side_effect = filter
        current = self.merge._refresh_resource_indexes("test-load")
        self.assertEqual([q.resources for q in queries], [["r0", "r1"], ["r2", "r3"], ["r4"]])
        self.assertEqual([q.chunk_sizes for q in queries], [[2], [2], [2]])
        self.assertEqual(alive_at_chunk_start, [["r0"], ["r2"]])
        self.assertIsNone(current)
        # Documents are sent in bulk requests bounded by the chunk size, every one of them sent.
        sent = [item for request in self.bulk_requests for item in request]
        self.assertEqual(sorted(i for idx, i in sent if idx == "resources"), ids)
        self.assertTrue(all(len(request) <= 2 + 1 for request in self.bulk_requests))

    def test_posted_exclusions_reach_the_merge_as_a_list(self):
        # The Celery task forwards the POSTed JSON string unchanged.
        self.prepare_merge()
        self.merge._validate_single_cards = Mock()
        result = self.merge.run_load_task("user", "test-load", "base", ["source"], '["parent", "child"]')
        self.assertTrue(result["success"])
        self.merge._validate_single_cards.assert_called_once_with([], ["source"], ["parent", "child"])
        self.assertEqual(self.merge._process_merge_resource.call_args.args[3], ["parent", "child"])

    def test_bulk_failure_leaves_merge_unindexed(self):
        self.prepare_merge()
        self.ns["es_bulk"].side_effect = RuntimeError("bulk item failed")
        result = self.merge.run_load_task("user", "test-load", "base", ["source"])
        self.assertFalse(result["success"])
        self.assertEqual(self.event.status, "unindexed")
        self.deleter.delete_index.assert_not_called()
        self.ns["se"].delete.assert_not_called()

    def test_edit_log_snapshots_are_read_only_for_resource_deletes(self):
        self.merge._refresh_resource_indexes("test-load")
        self.merge._deserialize_models.assert_called_once_with("source snapshot")

    def test_refused_undo_persists_error_after_rollback_without_relabeling_merge(self):
        message = "Cannot unload merge: a value changed after this merge; review later edits"
        self.merge.reverse_edit_log_entries.side_effect = ValueError(message)
        cursor = self.ns["connection"].cursor.return_value.__enter__.return_value
        writes = []
        cursor.execute.side_effect = lambda sql, params: writes.append((sql, params, self.atomic_depth))
        with self.assertRaisesRegex(ValueError, "review later edits"):
            self.merge.reverse_load("test-load")
        error_writes = [(params, depth) for sql, params, depth in writes if "error_message" in sql]
        self.assertEqual(error_writes, [((message, "test-load"), 0)])
        self.assertEqual([params[0] for sql, params, _ in writes if "SET status" in sql], ["reversing"])
        self.assertNotIn(("index", "base"), self.calls)
        self.assertEqual(self.atomic_depth, 0)

    def test_undo_index_failure_does_not_report_unloaded(self):
        self.resources["peer"].get_documents_to_index.side_effect = RuntimeError("index unavailable")
        with self.assertRaisesRegex(RuntimeError, "index unavailable"):
            self.merge.reverse_load("test-load")
        cursor = self.ns["connection"].cursor.return_value.__enter__.return_value
        statuses = [call.args[1][0] for call in cursor.execute.call_args_list if "SET status" in call.args[0]]
        self.assertIn("unindexed", statuses)
        self.assertNotIn("unloaded", statuses)
        self.assertTrue(any("error_message" in call.args[0] and
                            call.args[1] == ("index unavailable", "test-load")
                            for call in cursor.execute.call_args_list))

    def test_merge_index_failure_does_not_report_success(self):
        self.prepare_merge()
        self.deleter.delete_index.side_effect = RuntimeError("index unavailable")
        result = self.merge.run_load_task("user", "test-load", "base", ["source"])
        self.assertFalse(result["success"])
        self.assertEqual(self.event.status, "unindexed")
        self.assertIsNot(self.event.successful, True)

    def test_merge_rebuild_runs_after_database_transaction(self):
        self.prepare_merge()
        depths = []
        def fail_index():
            depths.append(self.atomic_depth)
            raise RuntimeError("index unavailable")
        self.resources["peer"].get_documents_to_index.side_effect = lambda **kw: fail_index()
        result = self.merge.run_load_task("user", "test-load", "base", ["source"])
        self.assertFalse(result["success"])
        self.assertEqual(depths, [0])
        self.assertEqual(self.event.status, "unindexed")
        self.assertTrue(self.event.complete)

    def test_empty_load_does_not_touch_any_index(self):
        self.logs.clear()
        self.merge._refresh_resource_indexes("empty-load")
        self.resource_model.assert_not_called()
        self.resource_model.objects.filter.assert_not_called()
        self.ns["se"].refresh.assert_not_called()

    def test_merge_database_failure_does_not_start_index_cleanup(self):
        self.prepare_merge()
        self.merge._process_merge_resource.side_effect = RuntimeError("invalid merge data")
        result = self.merge.run_load_task("user", "test-load", "base", ["source"])
        self.assertFalse(result["success"])
        self.assertEqual(self.event.status, "failed")
        self.deleter.delete_index.assert_not_called()
        self.ns["se"].refresh.assert_not_called()

    def test_refresh_failure_does_not_report_unloaded(self):
        self.ns["se"].refresh.side_effect = RuntimeError("refresh unavailable")
        with self.assertRaisesRegex(RuntimeError, "refresh unavailable"):
            self.merge.reverse_load("test-load")
        cursor = self.ns["connection"].cursor.return_value.__enter__.return_value
        statuses = [call.args[1][0] for call in cursor.execute.call_args_list if "SET status" in call.args[0]]
        self.assertEqual(statuses[-1], "unindexed")
        self.assertNotIn("unloaded", statuses)
        self.deleter.delete_index.assert_not_called()
        self.ns["se"].delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
