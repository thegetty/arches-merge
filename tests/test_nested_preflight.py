"""Single-occurrence conflict checks follow retained parent contexts."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from tests import test_single_cards as fixtures


class NestedPreflightTests(unittest.TestCase):
    def setUp(self):
        self.h = fixtures.SingleCardTests('runTest')
        self.h.setUp()

    def add(self, id, owner, group, data, parent=None, single=False):
        tile = self.h.add_tile(id, owner, group=group, data=data, parent=parent)
        if single:
            tile.nodegroup.cardinality = '1'
            self.h.tiles[id].nodegroup.cardinality = '1'
        return tile

    def test_conflicting_nested_singleton_under_matching_empty_roots_keeps_base(self):
        base = self.add('base-root', 'base', 'root', {}, single=True)
        source = self.add('source-root', 'source', 'root', {}, single=True)
        self.add('base-child', 'base', 'child', {'text': 'Base'}, base, True)
        self.add('source-child', 'source', 'child', {'text': 'Source'}, source, True)
        before = self.h.snapshot()
        self.h.merge._validate_single_cards(self.h.filter_tiles(resourceinstance='base'), ['source'])
        self.assertEqual(self.h.snapshot(), before)

    def test_cross_source_nested_singleton_conflict_is_rejected(self):
        for owner in ['first', 'second']:
            root = self.add(owner+'-root', owner, 'root', {}, single=True)
            self.add(owner+'-child', owner, 'child', {'text': owner}, root, True)
        with self.assertRaises(ValueError):
            self.h.merge._validate_single_cards([], ['first', 'second'])
        self.h.merge._validate_single_cards([], ['first', 'second'], ['second-child'])

    def test_repeated_parent_context_controls_singleton_conflicts(self):
        for owner in ['base', 'source']:
            root = self.add(owner+'-root', owner, 'repeat', {'name': 'Same'})
            self.add(owner+'-child', owner, 'child', {'text': owner}, root, True)
        before = self.h.snapshot()
        base_tiles = self.h.filter_tiles(resourceinstance='base')
        # A matched parent puts both children in one single-value context: the base is kept.
        self.h.merge._validate_single_cards(base_tiles, ['source'])
        self.assertEqual(self.h.snapshot(), before)

    def test_nested_blank_fill_is_simulated_without_mutating_tiles(self):
        for owner, value in [('base', None), ('source', 'Filled')]:
            root = self.add(owner+'-root', owner, 'root', {}, single=True)
            child = self.add(owner+'-child', owner, 'child', {'text': value}, root, True)
            self.add(owner+'-grandchild', owner, 'grandchild', {'text': value}, child, True)
        before = self.h.snapshot()
        self.h.merge._validate_single_cards(self.h.filter_tiles(resourceinstance='base'), ['source'])
        self.assertEqual(self.h.snapshot(), before)
    def test_equal_labels_with_different_parent_metadata_require_review(self):
        for owner in ['base', 'source']:
            root = self.add(owner+'-root', owner, 'repeat',
                {'label': {'en': {'value': 'Same', 'direction': 'ltr'}}, 'metadata': owner})
            self.add(owner+'-child', owner, 'child', {'text': owner}, root, True)
        with self.assertRaises(ValueError):
            self.h.merge._validate_single_cards(self.h.filter_tiles(resourceinstance='base'), ['source'])

    def test_excluding_parent_without_child_is_rejected_before_writes(self):
        parent=self.add('parent','source','root',{},single=True)
        self.add('child','source','child',{'text':'Filled'},parent,True)
        before=self.h.snapshot()
        with self.assertRaisesRegex(ValueError,'excluded parent'):
            self.h.merge._validate_single_cards([],['source'],['parent'])
        self.assertEqual(self.h.snapshot(),before)
        self.h.merge._validate_single_cards([],['source'],['parent','child'])

    def test_parent_tiles_match_when_their_data_compares_equal(self):
        # Equal as Python compares it (1 == 1.0, key order ignored, no data == {});
        # list order, types and provisional edits still tell parents apart.
        cases = [({'n': 1}, {'n': 1.0}, True), ({'a': 1, 'b': 2}, {'b': 2, 'a': 1}, True),
                 (None, {}, True), ({'n': [1, 2]}, {'n': [2, 1]}, False),
                 ({'n': 1}, {'n': '1'}, False), ({'n': 1}, 'provisional', False)]
        for first, second, same in cases:
            with self.subTest(first=first, second=second):
                self.setUp()
                for owner, data in [('first', first), ('second', second)]:
                    root = self.add(owner+'-root', owner, 'repeat', {} if data in (None, 'provisional') else data)
                    self.h.tiles[owner+'-root'].data = None if data is None else self.h.tiles[owner+'-root'].data
                    if data == 'provisional':
                        self.h.tiles[owner+'-root'].data = first
                        self.h.tiles[owner+'-root'].provisionaledits = {'user': {'value': first}}
                    self.add(owner+'-child', owner, 'child', {'text': owner}, root, True)
                # Matched parents share one single-value context, so the children conflict;
                # unmatched ones leave an unlabeled parent that needs review.
                with self.assertRaisesRegex(ValueError, 'Conflicting' if same else 'Ambiguous'):
                    self.h.merge._validate_single_cards([], ['first', 'second'])

    def test_many_repeated_cards_are_matched_without_comparing_every_pair(self):
        owners = [f'source-{i}' for i in range(200)]
        for i, owner in enumerate(owners):
            self.add(f'name-{i}', owner, 'names', {'name': f'Person {i}'})
        calls = []
        read = self.h.merge._get_tile_data
        self.h.merge._get_tile_data = lambda tile: calls.append(tile) or read(tile)
        self.h.merge._validate_single_cards([], owners)
        # A scan of every earlier candidate would read tile data about 40,000 times.
        self.assertLess(len(calls), 10 * len(owners))

    def test_parents_come_from_the_loaded_tiles_and_only_missing_ones_are_read(self):
        database, reads = {}, []

        class Row(SimpleNamespace):
            """Like the model: an unset parent is read from the database on first access."""
            @property
            def parenttile(self):
                if self.parenttile_id and self.__dict__.get('parent') is None:
                    reads.append(self.parenttile_id)
                    self.parent = database[self.parenttile_id]
                return self.__dict__.get('parent')

            @parenttile.setter
            def parenttile(self, parent):
                self.parent, self.parenttile_id = parent, parent and parent.tileid

        def row(id, parent_id):
            database[id] = Row(tileid=id, parenttile_id=parent_id, data={}, provisionaledits=None,
                               nodegroup=SimpleNamespace(nodegroupid=id, cardinality='1'))
            return database[id]

        rows = [row('grandchild', 'child'), row('child', 'root'), row('root', None)]
        objects = self.h.ns['models'].TileModel.objects
        objects.filter = lambda **kw: fixtures.fixtures.Query(rows)
        self.h.merge._validate_single_cards([], ['source'])
        self.assertEqual(reads, [])

        # A parent outside the loaded tiles is still found, so excluding it is still refused.
        row('outside', None)
        rows[:] = [row('orphan', 'outside')]
        with self.assertRaisesRegex(ValueError, 'excluded parent'):
            self.h.merge._validate_single_cards([], ['source'], ['outside'])
        self.assertEqual(reads, ['outside'])

    def test_source_tiles_are_read_as_plain_rows(self):
        self.add('source-name', 'source', 'names', {'name': 'Source'})
        self.h.ns['Tile'].objects.filter = Mock(
            side_effect=AssertionError('A Tile loads its own copy of the published graph'))
        self.h.merge._validate_single_cards([], ['source'])
