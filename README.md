# arches-resource-merge

`arches-resource-merge` is an Arches extension that adds a Bulk Data Manager ETL
module for merging resource instances.

The extension installs a `Merge Resources` task. It merges two or more resource
instances into a selected base resource, integrates data from the merge
resources into the base resource, and deletes the merged resources after the
merge completes. The task is reversible through the Bulk Data Manager task
history undo action.

## Requirements

- Python 3.10+
- Arches `>=7.6.17,<8.3.0`
- Django 4.2

## Installation

Install the package into the same Python environment that runs the host Arches
project:

```bash
pip install arches-resource-merge
```

For local development, install the checkout in editable mode:

```bash
pip install -e /path/to/arches-resource-merge
```

## Configure The Host Arches Project

Add `arches_resource_merge` to the host project's `INSTALLED_APPS` before
`arches.app`.

Example:

```python
INSTALLED_APPS = (
    # Django, Arches, and project apps...
    "arches_resource_merge",
)

# Keep arches.app last so extension templates and static assets can override
# core Arches files when needed.
INSTALLED_APPS += ("arches.app",)
```

### Bounded Task History

The plugin provides an `ETLManagerView` that counts history records in SQL and
fetches only the requested five-record page, rather than materializing all saved
merge snapshots on every poll. It retains the core view's permissions, response
format, and behavior for all other GET actions and POST operations. The history
list still includes all ETL modules, including CSV imports.

When the host uses its own URL configuration, import the plugin view there:

```python
from arches_resource_merge.views import ETLManagerView as MergeETLManagerView
```

Add this entry to the host's `urlpatterns` **before** its existing
`include("arches.urls")` entry:

```python
path("etl-manager", MergeETLManagerView.as_view(), name="etl_manager"),
```

The plugin's own URL configuration already registers this route. No frontend
changes or database migration are needed. Individual records on the selected
page still include their saved details, so an exceptionally large record can
remain expensive to display.

## Apply Migrations

Run the extension migration from the host Arches project:

```bash
python manage.py showmigrations arches_resource_merge
python manage.py migrate arches_resource_merge
```

The migration registers the Bulk Data Manager ETL module:

```text
name: Merge Resources
slug: Resources_merge
component: views/components/etl_modules/Resources_merge
backend module: Resources_merge.py
class: Resourcesmerge
```

Migration `0002` changes the component to
`views/components/etl_modules/arches-resource-merge`.

## Excluding Tiles

In the preview, Exclude on a tile leaves that tile and its descendants out of the
merge; Exclude on a nodegroup does the same for all its tiles. A child cannot be
included while its parent is excluded, and the merge refuses an excluded parent
whose child is still included. After changing exclusions, press Recalculate Dict
Counts: the counts and the warnings about dropped values and links are recomputed,
and Start and the CSV export stay disabled until they are. Excluded tiles are deleted with their
source resource, and undo restores them.

## Search Index After a Merge

After the database merge commits, every resource in the load's edit log is
reindexed in chunks of 250, the way Arches core's bulk indexer works: one shared
published graph per graph, node types from the full node table, and bulk requests
that fail the step on any rejected document. A merge that committed but could not
be indexed ends `unindexed`, not `failed`; reindex those resources before relying
on search.

## Optional Index for Large Databases

Before changing anything, preview and execution look for tiles that reference the
merged resources, including references whose relationship records are missing.
That lookup reads the `resourceId` values inside `tiles.tiledata`. Without an
index it scans the whole `tiles` table, which is fine on small databases but can
be slow on large ones.

Example measurements, each looking up three merge resources referenced by about
40 tiles:

| Database | Without the index (sequential scan) | With the index | Index build time / size |
|---|---:|---:|---:|
| ~6.4 million tiles (3.2 GB, PostgreSQL 14) | 2.6 – 3.3 s | 7 – 8 ms (202 ms first, uncached run) | 10 s / 56 MB |
| ~139 million tiles (78 GB, PostgreSQL 16) | 9 min 0 s – 9 min 19 s | 157 – 192 ms | 22 min / 1.4 GB |

On a few million tiles the index is optional. On a large database it turns a
lookup that runs before every preview and merge from minutes into milliseconds.

To speed it up, an administrator can create this expression index. The extension
does not create it:

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS arches_merge_incoming_resource_ids_gin
ON public.tiles USING gin (jsonb_path_query_array(tiledata, '$.*.resourceId'));
```

`CONCURRENTLY` keeps the table writable during the build, but the statement
cannot run inside a transaction and can take a long time on large tables.
Schedule it, check free disk space first, and confirm afterwards that the index is
valid (`pg_index.indisvalid`). If a build fails, drop the invalid index and retry.
To remove it:

```sql
DROP INDEX CONCURRENTLY IF EXISTS public.arches_merge_incoming_resource_ids_gin;
```

## Build Frontend Assets

After installing the extension or changing hosted apps, rebuild the host
project's frontend assets:

```bash
python manage.py generate_frontend_configuration
npm install
npm run build_development
```

For production deployments, use the host project's production build command.

## Basic Use

1. Start the host Arches application and Celery worker.
2. Open Bulk Data Manager.
3. Select `Merge Resources`.
4. Choose the base resource that should remain after the merge.
5. Choose the resources whose data should be merged into the base resource.
6. Run the task.
7. Use the task history undo action if a reversible merge needs to be rolled
   back.

## Single-Value Cards

For cards that allow one value (cardinality 1), including child cards such as a
timespan:

- A blank base value is filled from the merge resource.
- When both values are nonblank and differ, the base value is kept. A language
  the base lacks is still filled. No node is treated differently because of its
  name: a label follows the same rules as any other single value.
- Each kept base value and the dropped source value is listed in preview
  (`kept_base_values`). The load's change summary (`keptBaseValues`) records
  the node and tile ids, without the values. Native undo restores the dropped
  source tile exactly.
- The merge is still refused for conflicts in resource-instance and multi-value
  nodes, conflicts between merge resources over a value the base left blank,
  pending provisional edits, and ambiguous parent context. This is decided per
  part of the value: if the base has an English description but no French one,
  two merge resources with different French descriptions are refused, whatever
  their order.

## Links Between Merged Resources

A relationship between two resources of the same merge (for example a duplicate
place recorded as "part of" its base) would point the base at itself after the
merge. Such links are found before any change and removed after the merge, from
both the tile value and the relationship row. They are listed in preview
(`internal_links_dropped`) and in the load's change summary (`droppedInternalLinks`).
Native undo restores them exactly.

Links made in the Related Resources manager have no tile and no node. A link from
another resource to a merge resource is re-pointed to the base, and a link from a
merge resource to another resource is moved to the base. Undo restores both.

## URI Merging

Equivalent URI tiles collapse into one entry when they use the same URL node,
literal URI, and parent context. A nonblank source label can fill a blank retained
label. Different nonblank labels, other conflicting metadata, pending edits, and
directly attached relationship rows keep their separate entries. URI spelling is
not normalized and different model fields are not combined. Existing duplicates
already on the base are not retroactively removed.

Preview and execution share the matching rule. Descendants are processed after
their parents and reparented to the retained tile. The original source URI stays
intact until normal logged cleanup; label edits and child reparenting also use the
existing edit-log path. Native undo and its seven-day limit are unchanged.

Focused checks (no database required):

```bash
python -m unittest discover -s tests -p test_resources_merge.py -v
```

The preview and count-table checks run under Node:

```bash
node --test tests/test_dict_header_spans.cjs tests/test_preview_resource_identity.cjs
```

These checks use an in-memory ORM boundary, including native edit-log replay.
They do not replace approved database merge/unload and report acceptance tests.
Count-based runner validation can flag intentionally collapsed tiles for review;
verify semantic values and ownership instead of treating equal counts as proof.

## Development

Useful local checks:

```bash
python -m py_compile arches_resource_merge/etl_modules/Resources_merge.py
python manage.py check
npm run build_development
```

Run database-changing commands only against an approved local or test database.

With local test database settings configured, run the task-history regressions:

```bash
python manage.py test tests.integration.task_history_tests --settings=tests.test_settings
```

These check SQL pagination, response compatibility, inherited permissions, and
delegation of non-history operations using Django's isolated test database.
