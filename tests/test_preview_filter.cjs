const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'arches_resource_merge/media/js/views/components/etl_modules/arches-resource-merge.js'), 'utf8');

const groups = [
    {name: 'Professional Activity', nodegroupId: 'FB7C', branch_name: '', tiles: []},
    {name: 'Name of Person', nodegroupId: '4952', branch_name: '', tiles: [
        {tileId: '0d6b', resourceId: '01f9', tiledata: [['Name', 'Edward Nash']]}]},
];

function filter(query) {
    const begin = source.indexOf('    this.filterNodeGroups = () => {');
    const finish = source.indexOf('\n    };', begin) + '\n    };'.length;
    assert.ok(begin >= 0 && finish > begin);
    let shown;
    const self = {
        isFiltering() {}, currentPage() {}, getResourceDisplay: id => id,
        filterMergeableNodegroupsQuery: () => query,
        mergeableNodeGroups: () => groups,
        filteredMergeableNodeGroups: value => { shown = value; },
    };
    vm.runInNewContext(`(function () { ${source.slice(begin, finish)} this.filterNodeGroups(); }).call(self)`, {self, setTimeout: fn => fn()});
    return Array.from(shown, group => group.name);
}

test('the preview filter ignores case', () => {
    for (const query of ['professional', 'Professional', 'PROFESSIONAL', 'fb7c']) {
        assert.deepEqual(filter(query), ['Professional Activity'], query);
    }
    assert.deepEqual(filter('Edward Nash'), ['Name of Person']);
    assert.deepEqual(filter('Nothing'), []);
    assert.equal(filter('').length, 2);
});
