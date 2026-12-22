const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.join(__dirname, '..', 'arches_resource_merge');
const source = fs.readFileSync(path.join(root, 'media/js/views/components/etl_modules/arches-resource-merge.js'), 'utf8');

const groups = [
    {nodegroupId: 'statement', tiles: [{tileId: 'parent', parenttileid: null}]},
    {nodegroupId: 'statement-name', tiles: [{tileId: 'child', parenttileid: 'parent'}]},
];

function component() {
    const begin = source.indexOf('    self.buildTileTree = function');
    const finish = source.indexOf('    self.flattenGroupsToRows = function', begin);
    assert.ok(begin >= 0 && finish > begin);
    const alerts = [];
    let excluded = new Set();
    const self = {
        alert: alert => alerts.push(alert),
        excludedTileIds: value => (value ? (excluded = value) : excluded),
        mergeableNodeGroups: () => groups,
        filteredMergeableNodeGroups: () => groups,
    };
    function AlertViewModel(type, title, text) {
        Object.assign(this, {type, title, text});
    }
    const context = {self, AlertViewModel, console: {log() {}}};
    vm.runInNewContext(`(function () { ${source.slice(begin, finish)} }).call(self)`, context);
    return {self, alerts, excluded: () => Array.from(excluded).sort()};
}

test('including a child of an excluded parent alerts instead of doing nothing', () => {
    const toggles = [
        self => self.toggleExcludeTile('child'),
        self => self.toggleExcludeNodegroup('statement-name'),
    ];
    for (const toggleChild of toggles) {
        const {self, alerts, excluded} = component();
        self.toggleExcludeTile('parent');
        assert.deepEqual(excluded(), ['child', 'parent']);
        assert.equal(alerts.length, 0);
        toggleChild(self);
        assert.deepEqual(excluded(), ['child', 'parent']);
        assert.equal(alerts.length, 1);
        assert.equal(alerts[0].text, 'Include the parent tile first.');
        self.toggleExcludeTile('parent');
        toggleChild(self);
        assert.deepEqual(excluded(), ['child']);
        assert.equal(alerts.length, 1);
    }
});

test('Start says why it is disabled', () => {
    const begin = source.indexOf('    this.startDisabledReason =');
    const finish = source.indexOf('\n    });', begin) + '\n    });'.length;
    assert.ok(begin >= 0 && finish > begin);
    const reason = (dirty, recalculating) => {
        const self = {exclusionsDirty: () => dirty, isRecalculating: () => recalculating};
        vm.runInNewContext(`(function () { ${source.slice(begin, finish)} }).call(self)`, {self, ko: {pureComputed: fn => fn}});
        return self.startDisabledReason();
    };
    assert.equal(reason(false, false), '');
    assert.equal(reason(true, false), 'Recalculate Dict Counts before starting the merge');
    assert.ok(reason(true, true));
});

test('Preview again keeps excluded tiles listed and drops ids it no longer lists', () => {
    const begin = source.indexOf('    this.displayInformation = function');
    const finish = source.indexOf('\n    };', begin) + '\n    };'.length;
    assert.ok(begin >= 0 && finish > begin);
    const {self, excluded} = component();
    const observable = value => (...args) => (args.length ? (value = args[0]) : value);
    for (const name of ['isLoadingPreview', 'userName', 'mergeableNodeGroups', 'flagMessage', 'keptBaseValues',
        'internalLinksDropped', 'showPreviewWrite', 'showResults', 'showPreviewTableWrite', 'previewSortField',
        'previewSortDirection', 'currentPage', 'dictCounts', 'dictCountsKeys', 'dictCountsTable', 'message',
        'lastExcludedSnapshot', 'filteredMergeableNodeGroups']) {
        self[name] = observable();
    }
    self.addAllFormData = () => {};
    self.getExcludedSnapshot = () => JSON.stringify(excluded());
    // The new preview lists the excluded parent again but not 'gone', a tile of a removed resource.
    self.submit = () => ({
        then(callback) {
            callback({result: {info: 'Yes', data: groups}});
            return {always: done => done()};
        },
    });
    self.excludedTileIds(new Set(['parent', 'child', 'gone']));
    vm.runInNewContext(`(function () { ${source.slice(begin, finish)} }).call(self); self.displayInformation();`, {
        self,
        normalizeMergeableGroups: data => data,
        normalizeDictCounts: () => ({keys: [], rows: []}),
    });
    const listed = self.filteredMergeableNodeGroups().flatMap(group => group.tiles.map(tile => tile.tileId));
    assert.deepEqual(listed, ['parent', 'child']);
    assert.deepEqual(excluded(), ['child', 'parent']);
    assert.equal(self.lastExcludedSnapshot(), JSON.stringify(['child', 'parent']));
    self.toggleExcludeTile('parent');
    assert.deepEqual(excluded(), []);
});
