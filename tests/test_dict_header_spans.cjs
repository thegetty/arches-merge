const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.join(__dirname, '..', 'arches_resource_merge');
const source = fs.readFileSync(path.join(root, 'media/js/views/components/etl_modules/arches-resource-merge.js'), 'utf8');
const template = fs.readFileSync(path.join(root, 'templates/views/components/etl_modules/arches-resource-merge.htm'), 'utf8');
const backend = fs.readFileSync(path.join(root, 'etl_modules/Resources_merge.py'), 'utf8');

function withHeaderSpans() {
    const begin = source.indexOf('const withHeaderSpans =');
    const finish = source.indexOf('\n    });', begin) + '\n    });'.length;
    assert.ok(begin >= 0 && finish > begin);
    return vm.runInNewContext(`${source.slice(begin, finish)}; withHeaderSpans`);
}

function headerGroups(name, keys) {
    const marker = `this.${name} = ko.pureComputed(`;
    const begin = source.indexOf(marker);
    const finish = source.indexOf('\n    });', begin) + '\n    });'.length;
    assert.ok(begin >= 0 && finish > begin);
    const context = {
        ko: {pureComputed: fn => fn},
        withHeaderSpans: withHeaderSpans(),
        self: {dictCountsKeys: () => keys, finalDictCountsKeys: () => keys},
    };
    return vm.runInNewContext(`(function () { ${source.slice(begin, finish)}; return this.${name}(); }).call(self)`, context);
}

// The column order the UI uses: normalizeDictCounts sorts the backend's keys.
function sortedKeys(keys) {
    const begin = source.indexOf('const normalizeDictCounts =');
    const finish = source.indexOf('\n    };', begin) + '\n    };'.length;
    assert.ok(begin >= 0 && finish > begin);
    const normalize = vm.runInNewContext(`${source.slice(begin, finish)}; normalizeDictCounts`);
    return Array.from(normalize({Card: Object.fromEntries(keys.map(k => [k, 0]))}).keys);
}

const base = '65f196cf-3960-5dda-8500-000000000000';
const source1 = '75f19843-4be4-5bcd-83a4-769ef9452b20';

test('preview counts with an excluded tile get one header cell per column group', () => {
    // The column set from the reported glitch: Merge was drawn twice and Updated Base overflowed.
    const keys = [`${base}_post_merge`, `${source1}_excluded`, `${source1}_merged`, `${base}_pre`, `${source1}_added`];
    const groups = headerGroups('dictHeaderGroups', sortedKeys(keys));
    assert.deepEqual(groups.map(g => g.bottom), ['Pre Merge', 'Add', 'Ignore', 'Excluded', 'Post Merge']);
    const cells = groups.filter(g => g.span).map(g => [g.top, g.span]);
    assert.deepEqual(cells, [['Base', 1], ['Merge', 3], ['Updated Base', 1]]);
    assert.equal(groups.reduce((total, g) => total + g.span, 0), keys.length);
});

test('header spans cover each run of columns even when a label repeats later', () => {
    const spans = withHeaderSpans()([{top: 'A'}, {top: 'A'}, {top: ''}, {top: 'A'}, {top: 'B'}]);
    assert.deepEqual(spans.map(g => g.span), [2, 0, 1, 1, 1]);
    assert.equal(withHeaderSpans()([]).length, 0);
});

test('the final counts table uses the same spans', () => {
    const keys = [`${base}_pre`, `${source1}_added`, `${source1}_deleted`, `${base}_post`];
    const groups = headerGroups('finalDictHeaderGroups', keys);
    assert.deepEqual(groups.filter(g => g.span).map(g => [g.top, g.span]),
        [['Base', 1], ['Merge', 2], ['Updated Base', 1]]);
});

test('both count tables bind colspan to the span, and the backend writes the _excluded key', () => {
    assert.equal((template.match(/<!-- ko if: span -->/g) || []).length, 2);
    assert.equal((template.match(/colspan: span\b/g) || []).length, 2);
    assert.ok(backend.includes('"_excluded"'));
    assert.ok(!backend.includes('_exluded'));
});

test('the Exclude and Recalculate controls are shipped, not commented out', () => {
    for (const binding of ['toggleExcludeNodegroup(nodegroupId)', 'toggleExcludeTile(tileId)', 'click: recalculateDictCounts']) {
        const at = template.indexOf(binding);
        assert.ok(at >= 0, binding);
        const before = template.slice(0, at);
        // The nearest opening comment before the binding is closed before it.
        const open = before.lastIndexOf('<!--');
        assert.ok(open === -1 || before.indexOf('-->', open) !== -1, binding);
    }
});

test('the merge cannot start while exclusions are not yet recounted', () => {
    assert.match(template, /data-bind="click: write, enable: !startDisabledReason\(\)"/);
    // The reason is visible text the button points to, not a tooltip.
    assert.match(template, /aria-describedby="merge-start-reason"/);
    assert.match(template, /id="merge-start-reason" role="status"[^>]*data-bind="text: startDisabledReason"/);
    let submitted = false;
    const self = {exclusionsDirty: () => true, isRecalculating: () => false,
        showPreviewTableWrite: () => { submitted = true; }};
    const begin = source.indexOf('this.write = function () {');
    const finish = source.indexOf('\n    };', begin) + '\n    };'.length;
    const write = vm.runInNewContext(`(function () { ${source.slice(begin, finish)}; return this.write; }).call(self)`, {self, params: {}});
    write();
    assert.equal(submitted, false);
});
