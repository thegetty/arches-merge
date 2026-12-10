"""Single-occurrence cards must not discard nonblank source values."""
import copy
from types import SimpleNamespace
import unittest
from tests import test_resources_merge as fixtures


class SingleCardTests(unittest.TestCase):
    uri = fixtures.UriMergeTests.uri
    def setUp(self):
        fixtures.UriMergeTests.setUp(self)
        self.ns['NodeGroup'].objects.get=lambda **kw: SimpleNamespace(nodegroupid=kw['nodegroupid'],cardinality='1')
        self.merge.get_node=lambda key: SimpleNamespace(
            name='_label' if key=='label-node' else key,
            datatype='resource-instance-list' if key=='ref' else 'domain-value-list' if key=='domains' else 'date' if key=='birth-date' else 'string')

    def test_labels_follow_the_single_value_rules_whatever_the_node_name(self):
        # No node is treated specially by name: a label keeps a nonblank base value
        # (and reports it) and fills a blank one, at the top level or nested.
        source_value = {'en': {'value': 'Source label', 'direction': 'ltr'}}
        for node_name in ['_label', 'label', 'title']:
            base_values = [{'text': {'en': {'value': 'Base label', 'direction': 'ltr'}}},
                           {'text': None}, {'text': {}}, {}]
            for base_data in base_values:
                for nested in (False, True):
                    with self.subTest(node_name=node_name, base_data=base_data, nested=nested):
                        self.setUp()
                        self.merge.get_node = lambda key: SimpleNamespace(name=node_name, datatype='string')
                        parents = {}
                        if nested:
                            for owner in ('base', 'source'):
                                parents[owner] = self.add_tile(owner+'-root', owner, group='single', data={})
                        base = self.add_tile('base-label', 'base', group='single-child',
                                             parent=parents.get('base'), data=base_data)
                        self.tiles['base-label'].nodegroup.cardinality = '1'
                        base.nodegroup.cardinality = '1'
                        self.add_tile('source-label', 'source', group='single-child',
                                      parent=parents.get('source'), data={'text': source_value})
                        self.tiles['source-label'].nodegroup.cardinality = '1'
                        before = self.snapshot()
                        base_tiles = self.filter_tiles(resourceinstance='base')
                        self.merge._validate_single_cards(base_tiles, ['source'])
                        self.preview('source')
                        self.assertEqual(self.snapshot(), before)
                        self.merge._validate_single_cards(base_tiles, ['source'])
                        self.execute('source')
                        base_had_label = bool(base_data.get('text'))
                        self.assertEqual(self.tiles['base-label'].data,
                                         base_data if base_had_label else {'text': source_value})
                        self.assertEqual([k['sourceTile'] for k in self.merge._kept_base_values],
                                         ['source-label'] if base_had_label else [])
                        self.assertNotIn('source-label', self.tiles)
                        self.merge.reverse_edit_log_entries('test-load')
                        self.assertEqual(self.snapshot(), before)

    def test_source_label_transfers_when_base_has_no_label_card(self):
        self.add_tile('source-label','source',group='single',
                      data={'label-node':{'en':{'value':'source','direction':'ltr'}}})
        before=self.snapshot()
        self.merge._validate_single_cards([],['source'])
        self.assertIn('source-label',self.preview('source'))
        self.assertEqual(self.snapshot(),before)
        self.execute('source')
        self.assertEqual(self.tiles['source-label'].resourceinstance,'base')
        self.assertEqual(self.tiles['source-label'].data['label-node']['en']['value'],'source')
        self.merge.reverse_edit_log_entries('test-load')
        self.assertEqual(self.snapshot(),before)

    def test_two_sources_with_different_labels_and_no_base_label_are_refused(self):
        # Labels are not special: without a base value, the first source no longer wins by order.
        for owners in (['source','other'],['other','source']):
            with self.subTest(owners=owners):
                self.setUp()
                for owner in owners:
                    self.add_tile(owner+'-label',owner,group='single',
                                  data={'label-node':{'en':{'value':owner,'direction':'ltr'}}})
                with self.assertRaisesRegex(ValueError,'Conflicting nonblank'):
                    self.merge._validate_single_cards([],owners)

    def test_nested_single_value_conflicts_keep_base_and_replay_exactly(self):
        # Child single-value cards (e.g. a timespan under Group Formation) keep the base value.
        for key in ['label-node','birth-date']:
            with self.subTest(key=key):
                self.setUp()
                for owner in ['base','source']:
                    root=self.add_tile(owner+'-root',owner,group='single',data={})
                    child=self.add_tile(owner+'-child',owner,group='nested-single',parent=root,
                                        data={key:'1900-01-01' if owner=='base' else '1901-01-01'})
                    child.nodegroup.cardinality='1'
                    self.tiles[child.tileid].nodegroup.cardinality='1'
                before=self.snapshot()
                base_tiles=self.filter_tiles(resourceinstance='base')
                self.merge._validate_single_cards(base_tiles,['source'])
                self.assertEqual(self.merge._kept_base_values,[])
                self.preview('source')
                self.assertEqual(self.snapshot(),before)
                self.assertEqual([v['droppedValue'] for v in self.merge._kept_base_values],['1901-01-01'])
                self.merge._validate_single_cards(base_tiles,['source'])
                self.execute('source')
                self.assertEqual(self.tiles['base-child'].data[key],'1900-01-01')
                self.assertNotIn('source-child',self.tiles)
                self.assertEqual(self.merge._kept_base_values[0]['keptValue'],'1900-01-01')
                self.merge.reverse_edit_log_entries('test-load')
                self.assertEqual(self.snapshot(),before)

    def test_keep_base_does_not_cover_references_or_multi_value_nodes(self):
        base=self.add_tile('base-tile','base',group='single',
                           data={'ref':[{'resourceId':'peer','resourceXresourceId':'rx1','ontologyProperty':'a'}]})
        self.add_tile('source-tile','source',group='single',
                      data={'ref':[{'resourceId':'peer','resourceXresourceId':'rx2','ontologyProperty':'b'}]})
        with self.assertRaisesRegex(ValueError,'Conflicting nonblank'):
            self.merge._validate_single_cards([base],['source'])

    def test_blank_base_fills_from_source_and_replays_exactly(self):
        self.add_tile('base-tile','base',group='single',data={'text':None})
        self.add_tile('source-tile','source',group='single',data={'text':{'en':{'value':'Source','direction':'ltr'}}})
        before=self.snapshot()
        self.execute('source')
        self.assertEqual(self.tiles['base-tile'].data['text']['en']['value'],'Source')
        self.merge.reverse_edit_log_entries('test-load')
        self.assertEqual(self.snapshot(),before)

    def test_source_reference_moves_owner_and_tile_and_replays(self):
        self.add_tile('base-tile','base',group='single',data={'ref':None})
        self.add_tile('source-tile','source',group='single',data={'ref':[{'resourceId':'peer','resourceXresourceId':'rx'}]})
        self.relations['rx']=SimpleNamespace(resourcexid='rx',resourceinstanceidfrom='source',tileid='source-tile')
        before=self.snapshot()
        self.execute('source')
        self.assertEqual(self.tiles['base-tile'].data['ref'][0]['resourceId'],'peer')
        self.assertEqual(self.relations['rx'].resourceinstanceidfrom,'base')
        self.assertEqual(self.relations['rx'].tileid.tileid,'base-tile')
        self.merge.reverse_edit_log_entries('test-load')
        self.assertEqual(self.snapshot(),before)

    def test_link_between_cluster_members_is_dropped_not_turned_into_self_link(self):
        # place-2477: the merge resource linked to the base ("part of").
        self.add_tile('base-tile','base',group='single',data={'ref':None})
        self.add_tile('source-tile','source',group='single',
                      data={'ref':[{'resourceId':'base','resourceXresourceId':'rx'},
                                   {'resourceId':'peer','resourceXresourceId':'rp'}]})
        for rid, target in (('rx','base'),('rp','peer')):
            self.relations[rid]=SimpleNamespace(resourcexid=rid,resourceinstanceidfrom='source',
                                                resourceinstanceidto=target,tileid='source-tile')
        def delete_relation(rel):
            self.logs.append(SimpleNamespace(edittype='resourcexresource delete',
                                             oldvalue=('relation',rel.resourcexid,copy.deepcopy(self.relations[rel.resourcexid]))))
            del self.relations[rel.resourcexid]
        self.merge._resource_x_resource_delete=delete_relation
        before=self.snapshot()
        links=self.merge._internal_links(['base','source'])
        self.assertEqual(list(links),['rx'])
        self.execute('source')
        self.merge._drop_internal_links('base',links)
        self.assertEqual(self.tiles['base-tile'].data['ref'],[{'resourceId':'peer','resourceXresourceId':'rp'}])
        self.assertNotIn('rx',self.relations)
        self.assertEqual(self.relations['rp'].resourceinstanceidfrom,'base')
        self.assertEqual([d['relationship'] for d in self.merge._dropped_internal_links],['rx'])
        self.merge.reverse_edit_log_entries('test-load')
        self.assertEqual(self.snapshot(),before)

    def test_internal_link_without_tile_or_with_single_reference_is_dropped(self):
        # Post-merge state: the link already points base -> base.
        for tileid, data in ((None, None), ('base-tile', {'resourceId':'base','resourceXresourceId':'rx'})):
            with self.subTest(tileid=tileid):
                self.setUp()
                self.add_tile('base-tile','base',group='single',data={'ref':data})
                self.relations['rx']=SimpleNamespace(resourcexid='rx',resourceinstanceidfrom='base',
                                                     resourceinstanceidto='base',tileid=tileid)
                self.merge._resource_x_resource_delete=lambda rel: self.relations.pop(rel.resourcexid)
                self.merge._drop_internal_links('base',{'rx':{'relationship':'rx'}})
                self.assertNotIn('rx',self.relations)
                self.assertIsNone(self.tiles['base-tile'].data['ref'])
                self.assertEqual(self.merge._dropped_internal_links[0]['baseTile'],tileid)

    def test_conflicting_scalar_keeps_base_and_records_dropped_value(self):
        base=self.add_tile('base-tile','base',group='single',
                           data={'text':{'en':{'value':'Base','direction':'ltr'}}})
        self.add_tile('source-tile','source',group='single',
                      data={'text':{'en':{'value':'Source','direction':'ltr'},
                                    'fr':{'value':'Source FR','direction':'ltr'}}})
        before=self.snapshot()
        self.merge._validate_single_cards([base], ['source'])
        self.assertEqual(self.snapshot(),before)
        self.execute('source')
        # The conflicting leaf keeps the base; a language the base lacks is still filled.
        self.assertEqual(self.tiles['base-tile'].data['text']['en']['value'],'Base')
        self.assertEqual(self.tiles['base-tile'].data['text']['fr']['value'],'Source FR')
        self.assertEqual(self.merge._kept_base_values[0]['sourceTile'],'source-tile')
        self.merge.reverse_edit_log_entries('test-load')
        self.assertEqual(self.snapshot(),before)
        # Without validated base originals the strict refusal still applies.
        self.setUp()
        base=self.add_tile('base-tile','base',group='single',data={'text':'Base'})
        source=self.add_tile('source-tile','source',group='single',data={'text':'Source'})
        with self.assertRaisesRegex(ValueError,'Conflicting nonblank'):
            self.merge._process_merge_tile('source',source,'base',[base])

    def test_conflict_between_sources_on_a_leaf_the_base_left_blank_is_refused_in_any_order(self):
        # Review #3: base has "en", both duplicates fill "fr" differently.
        def text(**values):
            return {'text':{lang:{'value':value,'direction':'ltr'} for lang,value in values.items()}}
        for order in (['first','second'],['second','first']):
            with self.subTest(order=order):
                self.setUp()
                base=self.add_tile('base-tile','base',group='single',data=text(en='Bridge'))
                self.add_tile('first-tile','first',group='single',data=text(fr='Pont'))
                self.add_tile('second-tile','second',group='single',data=text(fr='Passerelle'))
                before=self.snapshot()
                with self.assertRaisesRegex(ValueError,'Conflicting nonblank.*node text'):
                    self.merge._validate_single_cards([base],order)
                self.assertEqual(self.snapshot(),before)
                # One duplicate alone fills the blank language and keeps nothing.
                self.merge._validate_single_cards([base],order[:1])
                self.preview(order[0])
                self.assertEqual(self.merge._kept_base_values,[])
        # A leaf the base had is still kept, and the report names the original base value.
        self.setUp()
        base=self.add_tile('base-tile','base',group='single',data=text(en='Bridge'))
        self.add_tile('first-tile','first',group='single',data=text(fr='Pont'))
        self.add_tile('second-tile','second',group='single',data=text(en='Viaduct',fr='Pont'))
        self.merge._validate_single_cards([base],['first','second'])
        self.preview('first','second')
        self.assertEqual([(v['sourceTile'],v['keptValue']) for v in self.merge._kept_base_values],
                         [('second-tile',text(en='Bridge')['text'])])

    def test_recalculate_validates_before_counting_like_the_preview(self):
        # Review B1: preview approved a single-value conflict, Recalculate then raised a 500.
        self.add_tile('base-tile','base',group='single',data={'text':'Base description'})
        self.add_tile('source-tile','source',group='single',data={'text':'Duplicate description'})
        self.ns['Resource']=SimpleNamespace(objects=SimpleNamespace(get=lambda **kw: SimpleNamespace(graph_id='graph')))
        self.ns['Graph']=SimpleNamespace(objects=SimpleNamespace(get=lambda **kw: SimpleNamespace(graphid='graph')))
        self.merge.get_source_references_ids=lambda graphid: []
        self.merge.get_name_card=lambda tile: ('Description', tile.nodegroup.nodegroupid)
        self.merge.get_card_name_by_nodegroupid=lambda nodegroupid: 'Description'
        self.merge._get_card_label=lambda nodegroupid: 'Statement'
        self.merge._get_widget_label=lambda node, nod: 'Description'
        # A link between the two resources, held by a tile the user may exclude.
        self.add_tile('link-tile','source',data={'ref':[{'resourceId':'base','resourceXresourceId':'rx'}]})
        self.relations['rx']=SimpleNamespace(resourcexid='rx',resourceinstanceidfrom='source',
                                             resourceinstanceidto='base',tileid='link-tile')
        before=self.snapshot()
        for excluded, links in (('', ['rx']), ('[]', ['rx']), ('["link-tile"]', [])):
            with self.subTest(excluded=excluded):
                request=SimpleNamespace(POST={'resourceBase':'base','mergeResources':'source',
                                              'excluded_tile_ids':excluded})
                result=self.merge.recalculate_dict(request)
                self.assertEqual(result['data']['info'],'Yes')
                self.assertIn('Description',result['data']['dict_counts'])
                # The warning is refreshed with the exclusions (review #5).
                self.assertEqual([(k['sourceTile'],k['label']) for k in result['data']['kept_base_values']],
                                 [('source-tile','Description')])
                self.assertEqual([l['relationship'] for l in result['data']['internal_links_dropped']],links)
                self.assertEqual(self.snapshot(),before)
        # A conflict the merge would refuse is reported, not raised.
        self.add_tile('other-tile','other',group='single',data={'text':'Other description'})
        self.tiles['base-tile'].data={'text':None}
        request=SimpleNamespace(POST={'resourceBase':'base','mergeResources':'source,other'})
        result=self.merge.recalculate_dict(request)
        self.assertEqual(result['data']['info'],'No')
        self.assertIn('Conflicting nonblank',result['data']['info_message'])

    def test_recalculate_works_on_a_graph_without_source_reference_node(self):
        # Issue #24: the fallback was the string "0", which was then looked up as a nodegroup.
        self.add_tile('source-tile','source',group='single',data={'text':'Duplicate description'})
        self.ns['Resource']=SimpleNamespace(objects=SimpleNamespace(get=lambda **kw: SimpleNamespace(graph_id='graph')))
        self.ns['Graph']=SimpleNamespace(objects=SimpleNamespace(get=lambda **kw: SimpleNamespace(graphid='graph')))
        self.add_tile('base-tile','base',group='other',data={'text':'Base'})
        self.merge.get_source_references_ids=lambda graphid: []
        self.merge.get_name_card=lambda tile: ('Description', tile.nodegroup.nodegroupid)
        def card_name(nodegroupid):
            if nodegroupid in (None, '0'):
                raise ValueError(f'"{nodegroupid}" is not a valid UUID')
            return 'Description'
        self.merge.get_card_name_by_nodegroupid=card_name
        self.merge._get_card_label=lambda nodegroupid: 'Statement'
        self.merge._get_widget_label=lambda node, nod: 'Description'
        self.assertIsNone(self.merge._source_reference_nodeid('graph'))
        request=SimpleNamespace(POST={'resourceBase':'base','mergeResources':'source'})
        result=self.merge.recalculate_dict(request)
        self.assertEqual(result['data']['info'],'Yes')
        self.merge.get_source_references_ids=lambda graphid: ['ref-node']
        self.assertEqual(self.merge._source_reference_nodeid('graph'),'ref-node')

    def test_excluding_a_parent_with_its_children_leaves_them_out_and_undo_restores(self):
        # Issue #25: the UI excludes a tile together with its descendants.
        self.add_tile('base-tile','base',group='other',data={'text':'Base'})
        parent=self.add_tile('parent','source',group='root',data={'text':'Parent'})
        self.add_tile('child','source',group='child',parent=parent,data={'text':'Child'})
        self.add_tile('kept','source',group='kept',data={'text':'Kept'})
        excluded=['parent','child']
        before=self.snapshot()
        base_tiles=self.filter_tiles(resourceinstance='base')
        self.merge._validate_single_cards(base_tiles,['source'],excluded)
        added=self.preview('source',excluded=excluded)
        self.assertEqual(self.snapshot(),before)
        self.assertNotIn('parent',added)
        self.assertNotIn('child',added)
        self.assertIn('kept',added)
        self.merge._uri_tile_replacements={}
        self.merge._process_merge_resource('source','base',base_tiles,excluded)
        self.cleanup('source')
        self.assertEqual(self.tiles['kept'].resourceinstance,'base')
        self.assertNotIn('parent',self.tiles)
        self.assertNotIn('child',self.tiles)
        self.merge.reverse_edit_log_entries('test-load')
        self.assertEqual(self.snapshot(),before)
        # Excluding the parent alone would orphan an included child: refused before any write.
        with self.assertRaisesRegex(ValueError,'excluded parent'):
            self.merge._validate_single_cards(base_tiles,['source'],['parent'])

    def test_multi_value_datatype_unions_instead_of_conflicting(self):
        # domain-value-list is detected through collects_multiple_values().
        base=self.add_tile('base-tile','base',group='single',data={'domains':['a']})
        source=self.add_tile('source-tile','source',group='single',data={'domains':['b']})
        self.assertEqual(self.merge._single_card_data(base, source)['domains'],['a','b'])

    def test_preflight_detects_conflict_between_sources_with_empty_base(self):
        self.add_tile('first','source',group='single',data={'text':'First'})
        self.add_tile('second','other',group='single',data={'text':'Second'})
        before=self.snapshot()
        with self.assertRaises(ValueError):self.merge._validate_single_cards([],['source','other'])
        self.assertEqual(self.snapshot(),before)
        self.merge._validate_single_cards([],['source','other'],['second'])

    def test_lists_union_and_duplicate_reference_keeps_retained_identity(self):
        left={'resourceId':'peer','resourceXresourceId':'base-rx'}
        right={'resourceId':'peer','resourceXresourceId':'source-rx'}
        self.assertEqual(self.merge._single_card_value([left],[right]),[left])
        left['ontologyProperty']=''
        right['ontologyProperty']='filled'
        self.assertEqual(self.merge._single_card_value([left],[right])[0]['ontologyProperty'],'filled')
        self.assertEqual(self.merge._single_card_value(['a'],['b']),['a','b'])
        self.assertEqual(self.merge._single_card_value({'en':{'value':None}}, {'en':{'value':'Filled'}}),{'en':{'value':'Filled'}})

    def test_nested_blank_fill_moves_into_existing_child_and_restores(self):
        base=self.add_tile('base-root','base',group='single',data={})
        source=self.add_tile('source-root','source',group='single',data={})
        self.add_tile('base-child','base',group='single-child',parent=base,data={'text':None})
        self.add_tile('source-child','source',group='single-child',parent=source,data={'text':'Filled'})
        before=self.snapshot()
        self.execute('source')
        self.assertEqual(self.tiles['base-child'].data['text'],'Filled')
        self.assertNotIn('source-child',self.tiles)
        self.merge.reverse_edit_log_entries('test-load')
        self.assertEqual(self.snapshot(),before)

    def test_scalar_reference_child_transfer_logs_owner_for_unload(self):
        self.add_tile('base-root','base',group='single',data={})
        source=self.add_tile('source-root','source',group='single',data={})
        self.add_tile('child','source',group='single-child',parent=source,data={'ref':{'resourceId':'peer','resourceXresourceId':'rx'}})
        self.relations['rx']=SimpleNamespace(resourcexid='rx',resourceinstanceidfrom='source',tileid='child')
        before=self.snapshot()
        self.execute('source')
        self.assertEqual(self.tiles['child'].parenttile.tileid,'base-root')
        self.assertEqual(self.tiles['child'].resourceinstance,'base')
        self.assertEqual(self.relations['rx'].resourceinstanceidfrom,'base')
        self.merge.reverse_edit_log_entries('test-load')
        self.assertEqual(self.snapshot(),before)

for name in ['get_tile','filter_tiles','filter_relations','save','delete_tile','deserialize','snapshot','cleanup','execute','preview']:
    setattr(SingleCardTests,name,getattr(fixtures.UriMergeTests,name))

def single_tile(self, id, owner, **kwargs):
    tile=fixtures.UriMergeTests.add_tile(self,id,owner,**kwargs)
    if kwargs.get('group')=='single':
        tile.nodegroup.cardinality='1'
        self.tiles[id].nodegroup.cardinality='1'
    return tile
SingleCardTests.add_tile=single_tile
