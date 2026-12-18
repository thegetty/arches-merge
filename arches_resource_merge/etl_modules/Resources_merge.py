import json
import logging
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from arches import __version__ as arches_version
import arches.app.utils.task_management as task_management
from arches.app.etl_modules.base_data_editor import BaseBulkEditor, HttpRequest
from arches.app.etl_modules.decorators import load_data_async
from arches.app.models.models import (
    CardModel,
    CardXNodeXWidget,
    EditLog,
    GeoJSONGeometry,
    LoadEvent,
    Node,
    NodeGroup,
    ResourceXResource,
    User,
)
from arches.app.models.resource import Resource
from arches.app.models.tile import Tile
from arches.app.tasks import index_resource
from arches.app.utils.decorators import user_created_transaction_match
from arches.app.search.search_engine_factory import SearchEngineInstance as se
from arches.app.search.mappings import RESOURCES_INDEX, TERMS_INDEX
from arches.app.utils import import_class_from_string
from django.conf import settings
from elasticsearch.helpers import bulk as es_bulk
from django.contrib.auth.models import AbstractUser, AnonymousUser
from django.apps import apps
from django.core import serializers
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.db.models import Max, Model, Prefetch
from arches.app.models import models
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from arches.app.datatypes.datatypes import DataTypeFactory
from arches.app.models.graph import Graph
from packaging.version import Version


import arches_resource_merge.tasks as tasks


details = {
    "etlmoduleid": "",
    "name": "Merge Resources",
    "description": "Merge two or more resources into one resource",
    "etl_type": "edit",
    "component": "views/components/etl_modules/arches-resource-merge",
    "componentname": "arches-resource-merge",
    "modulename": "Resources_merge.py",
    "classname": "Resourcesmerge",
    "config": {"bgColor": "#f5c60a", "circleColor": "#f9dd6c"},
    "icon": "fa fa-upload",
    "slug": "Resources_merge",
    "helpsortorder": 8,
    "helptemplate": "Resources_merge-help",
    "reversible": True,
}

logger = logging.getLogger(__name__)

ALLOWED_UNDO_DAYS = 7
# Resources built per query and documents per bulk request in the post-merge reindex.
INDEX_CHUNK_SIZE = 250

if Version(arches_version) >= Version("8.0"):
    RXR_FROM_FIELD = "from_resource"
    RXR_TO_FIELD = "to_resource"
    RXR_NODE_FIELD = "node"
    RXR_TILE_FIELD = "tile"
else:
    RXR_FROM_FIELD = "resourceinstanceidfrom"
    RXR_TO_FIELD = "resourceinstanceidto"
    RXR_NODE_FIELD = "nodeid"
    RXR_TILE_FIELD = "tileid"

RXR_LOG_FIELD_ALIASES = {
    RXR_FROM_FIELD: (
        RXR_FROM_FIELD,
        "resourceinstanceidfrom"
        if RXR_FROM_FIELD != "resourceinstanceidfrom"
        else "from_resource",
    ),
    RXR_TO_FIELD: (
        RXR_TO_FIELD,
        "resourceinstanceidto"
        if RXR_TO_FIELD != "resourceinstanceidto"
        else "to_resource",
    ),
}


class MissingRequiredInputError(Exception):
    pass


def _list_values(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _frozen(value: Any) -> Any:
    """Hashable form of tile data that is equal exactly when the data is (1 == 1.0 == True)."""
    if isinstance(value, dict):
        return frozenset((key, _frozen(item)) for key, item in value.items())
    if isinstance(value, list):
        return tuple(_frozen(item) for item in value)
    return value


def _resource_references(value: Any) -> list[dict]:
    return [
        item for item in _list_values(value)
        if isinstance(item, dict) and item.get("resourceId")
    ]


def log_event_details(loadid: str | None, message: str):
    if not loadid:
        return

    event = LoadEvent.objects.get(loadid=loadid)

    if not event.load_description:
        event.load_description = ""
    event.load_description += message
    event.save()


class SnapshotJSONEncoder(DjangoJSONEncoder):
    def default(self, value):
        # Undo snapshots must retain the database's full datetime precision.
        if isinstance(value, datetime):
            return value.isoformat().replace("+00:00", "Z")
        return super().default(value)


class Resourcesmerge(BaseBulkEditor):
    loadid: str | None
    userid: str
    user: AbstractUser | AnonymousUser | None
    nodegroups: dict[str, NodeGroup]

    def __init__(self, request: HttpRequest | None = None, loadid: str | None = None):
        super().__init__(request, loadid)
        self.nodegroups = {}
        self._card_label_cache: dict[str, str] = {}
        self._preview_node_order_cache: dict[str, list[str]] = {}
        self._preview_nodegroup_meta_cache: dict[str, dict[str, Any]] = {}
        self._preview_graph_card_order_cache: dict[str, dict[str, int]] = {}

        self.user = request.user if request else None
        self.datatype_factory = DataTypeFactory()
        self.node_lookup = {}
        self._uri_tile_replacements: dict[str, Tile] = {}

    def _serialize_obj(self, obj: Model) -> str:
        return serializers.serialize("json", [obj], cls=SnapshotJSONEncoder)

    def _tile_delete(self, tile: Tile):
        tile.save_edit(
            user=self.user,
            old_value=self._serialize_obj(tile),
            edit_type="tile delete",
            transaction_id=self.loadid,
        )
        _ = super(Tile, tile).delete()

    def _tile_save(self, tile: Tile):
        old_tile = models.TileModel.objects.get(pk=tile.tileid)
        old_value = json.loads(self._serialize_obj(old_tile))
        # Keep the existing proxy model label for native undo compatibility.
        old_value[0]["model"] = Tile._meta.label_lower
        if str(old_tile.resourceinstance_id) != str(tile.resourceinstance_id):
            # Arches names a resource after its first tile, so a tile moved to the base
            # goes after the base's own tiles and does not replace its name.
            siblings = models.TileModel.objects.filter(
                resourceinstance_id=tile.resourceinstance_id,
                nodegroup_id=tile.nodegroup_id,
                parenttile_id=tile.parenttile_id,
            )
            last = siblings.aggregate(last=Max("sortorder"))["last"]
            if last is None and siblings.exists():
                # Core saves a NULL sortorder as max + 1, which sorts before the base's NULL tiles and
                # takes the name, so number the base tiles first, in the order core reads them now.
                for last, row in enumerate(list(siblings.order_by("sortorder"))):
                    sibling = Tile.objects.get(pk=row.tileid)
                    sibling.sortorder = last
                    self._tile_save(sibling)
            if last is not None:
                tile.sortorder = last + 1
        # Log after saving: core numbers a NULL sortorder on save, and undo compares against this value.
        _ = super(Tile, tile).save()
        tile.save_edit(
            user=self.user,
            new_value=self._serialize_obj(tile),
            old_value=json.dumps(old_value),
            edit_type="tile edit",
            transaction_id=self.loadid,
        )

    def _resource_x_resource_save(self, resource_x_resource: ResourceXResource):
        old_resource_x_resource = ResourceXResource.objects.get(
            pk=resource_x_resource.resourcexid
        )
        edit = EditLog()
        edit.oldvalue = self._serialize_obj(old_resource_x_resource)
        edit.newvalue = self._serialize_obj(resource_x_resource)
        edit.timestamp = datetime.now()
        edit.nodegroupid = self._rxr_nodegroup_id(resource_x_resource)
        edit.edittype = "resourcexresource edit"
        edit.transactionid = UUID(self.loadid)
        edit.save()
        resource_x_resource.save()

    def _resource_x_resource_delete(self, resource_x_resource: ResourceXResource):
        edit = EditLog()
        edit.oldvalue = self._serialize_obj(resource_x_resource)
        edit.timestamp = datetime.now()
        edit.edittype = "resourcexresource delete"
        edit.nodegroupid = self._rxr_nodegroup_id(resource_x_resource)
        edit.transactionid = UUID(self.loadid)
        edit.save()

        resource_x_resource.delete()

    def _resource_delete(self, resource: Resource):
        edit = EditLog()
        edit.oldvalue = self._serialize_obj(resource)
        edit.timestamp = datetime.now()
        edit.edittype = "delete"
        edit.transactionid = UUID(self.loadid)
        edit.save()

        _ = super(Resource, resource).delete()

    def _get_card_label(self, nodegroupid: str | None) -> str:
        if not nodegroupid:
            return _("Resource data")

        nodegroup_key = str(nodegroupid)
        if nodegroup_key in self._card_label_cache:
            return self._card_label_cache[nodegroup_key]

        label = nodegroup_key
        card = CardModel.objects.filter(nodegroup_id=nodegroupid).first()
        if card and card.name:
            label = str(card.name)

        self._card_label_cache[nodegroup_key] = label
        return label

    def _deserialize_models(self, value: Any) -> list[Model]:
        if not value:
            return []

        serialized = ""
        if isinstance(value, str):
            serialized = value
        elif isinstance(value, list):
            serialized = json.dumps(value)
        elif isinstance(value, dict):
            serialized = json.dumps([value])
        else:
            try:
                serialized = json.dumps(value)
            except TypeError:
                return []

        models_list: list[Model] = []
        try:
            records = json.loads(serialized)
            for record in records:
                # These callers only read fields; restoration still uses the saved label.
                if record.get("model") == "models.tile":
                    record["model"] = "models.tilemodel"
            for obj in serializers.deserialize("json", json.dumps(records)):
                models_list.append(obj.object)
        except Exception:
            return []

        return models_list

    def _extract_related_resource_id(
        self, instance: Model, attr_name: str
    ) -> str | None:
        if not instance:
            return None

        attr_value = getattr(instance, attr_name, None)
        if attr_value:
            if hasattr(attr_value, "resourceinstanceid"):
                return str(attr_value.resourceinstanceid)
            if hasattr(attr_value, "pk"):
                return str(attr_value.pk)
            return str(attr_value)

        attr_id_value = getattr(instance, f"{attr_name}_id", None)
        if attr_id_value:
            return str(attr_id_value)

        return None

    def _get_resource_id_from_log_value(self, value: Any, attr_name: str) -> str | None:
        field_names = RXR_LOG_FIELD_ALIASES.get(attr_name, (attr_name,))
        for obj in self._deserialize_models(value):
            for field_name in field_names:
                resource_id = self._extract_related_resource_id(
                    obj, field_name + "_id"
                )
                if resource_id:
                    return resource_id
        return None

    def _format_edit_log_label(self, log: EditLog) -> str:
        label = (
            log.resourcedisplayname
            if not log.nodegroupid and log.resourcedisplayname
            else self._get_card_label(log.nodegroupid)
        )
        tile_id = str(log.tileinstanceid) if log.tileinstanceid else ""
        return f"{label} ({tile_id[:8]})" if tile_id else label

    def _stringify_change_value(self, value: Any) -> str:
        if value is None:
            return ""

        if isinstance(value, str):
            text = value
        else:
            try:
                text = json.dumps(value, ensure_ascii=False)
            except TypeError:
                text = str(value)

        return text

    def _summarize_model_instance(self, instance: Model) -> str:
        if hasattr(instance, "data") and getattr(instance, "data"):
            return self._stringify_change_value(instance.data)

        text_fields: list[str] = []
        for attr in (
            "displayname",
            "name",
            "relationshiptype",
            "inverserelationshiptype",
            "notes",
        ):
            value = getattr(instance, attr, None)
            if callable(value):
                try:
                    value = value()
                except Exception:
                    value = None
            if value:
                text_fields.append(f"{attr}: {value}")

        if text_fields:
            return "; ".join(text_fields)

        identifier = getattr(instance, "pk", None) or getattr(instance, "id", None)
        return f"ID: {identifier}" if identifier else ""

    def _summarize_value(self, value: Any) -> str:
        models = self._deserialize_models(value)
        for obj in models:
            summary = self._summarize_model_instance(obj)
            if summary:
                return summary

        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return self._stringify_change_value(parsed)
            except json.JSONDecodeError:
                return self._stringify_change_value(value)

        if value:
            return self._stringify_change_value(value)

        return ""

    def _detail_for_category(self, log: EditLog, category: str) -> str:
        preferred_value = (
            (log.oldvalue if category == "deleted" else log.newvalue)
            or log.oldvalue
            or log.newvalue
        )

        detail = self._summarize_value(preferred_value)
        return detail if detail else _("No data recorded")

    def _categorize_edit_log_entry(
        self, base_resource_id: str | None, log: EditLog
    ) -> str | None:
        fallback_categories = {
            "tile edit": "changed",
            "tile delete": "deleted",
            "resourcexresource edit": "changed",
            "resourcexresource delete": "deleted",
            "delete": "deleted",
        }

        base_id = str(base_resource_id) if base_resource_id else None
        log_resource_id = (
            str(log.resourceinstanceid) if log.resourceinstanceid else None
        )
        edittype = (log.edittype or "").lower()

        if edittype == "tile edit":
            if base_id and log_resource_id == base_id:
                previous_owner = self._get_resource_id_from_log_value(
                    log.oldvalue, "resourceinstance"
                )
                if not previous_owner or previous_owner != base_id:
                    return "added"
                return "changed"
            return fallback_categories.get(edittype)

        if edittype == "tile delete":
            impacted_resource = log_resource_id or self._get_resource_id_from_log_value(
                log.oldvalue, "resourceinstance"
            )
            if base_id and impacted_resource == base_id:
                return "deleted"
            return fallback_categories.get(edittype)

        if edittype == "resourcexresource edit":
            new_from = self._get_resource_id_from_log_value(
                log.newvalue, RXR_FROM_FIELD
            )
            new_to = self._get_resource_id_from_log_value(
                log.newvalue, RXR_TO_FIELD
            )
            old_from = self._get_resource_id_from_log_value(
                log.oldvalue, RXR_FROM_FIELD
            )
            old_to = self._get_resource_id_from_log_value(
                log.oldvalue, RXR_TO_FIELD
            )

            new_involvement = any(
                rid == base_id for rid in (new_from, new_to) if rid is not None
            )
            old_involvement = any(
                rid == base_id for rid in (old_from, old_to) if rid is not None
            )

            if new_involvement and not old_involvement:
                return "added"
            if not new_involvement and old_involvement:
                return "deleted"
            if new_involvement and old_involvement:
                return "changed"
            return fallback_categories.get(edittype)

        if edittype == "resourcexresource delete":
            old_from = self._get_resource_id_from_log_value(
                log.oldvalue, RXR_FROM_FIELD
            )
            old_to = self._get_resource_id_from_log_value(
                log.oldvalue, RXR_TO_FIELD
            )
            if base_id and any(
                rid == base_id for rid in (old_from, old_to) if rid is not None
            ):
                return "deleted"
            return fallback_categories.get(edittype)

        if edittype == "delete":
            deleted_resource = self._get_resource_id_from_log_value(
                log.oldvalue, "resourceinstance"
            )
            if base_id and deleted_resource == base_id:
                return "deleted"
            return fallback_categories.get(edittype)

        return fallback_categories.get(edittype)

    def _build_change_summary(
        self, base_resource_id: str | None
    ) -> dict[str, list[dict[str, str]]]:
        summary = {"added": [], "changed": [], "deleted": []}
        seen_labels: dict[str, set[tuple[str, str]]] = {
            "added": set(),
            "changed": set(),
            "deleted": set(),
        }
        if not self.loadid:
            return summary

        edit_logs = (
            EditLog.objects.filter(
                transactionid=self.loadid,
                edittype__in=(
                    "tile edit",
                    "tile delete",
                    "resourcexresource edit",
                    "resourcexresource delete",
                    "delete",
                ),
            )
            .order_by("timestamp")
            .all()
        )

        for log in edit_logs:
            category = self._categorize_edit_log_entry(base_resource_id, log)
            if not category:
                continue

            label = self._format_edit_log_label(log)
            detail = self._detail_for_category(log, category)
            dedupe_key = (label, detail)
            if dedupe_key in seen_labels[category]:
                continue
            if log.edittype == "delete":
                edit_log = "resource"
            elif log.edittype in ("tile delete", "tile edit"):
                edit_log = "tile"
            elif log.edittype in ("resourcexresource delete", "resourcexresource edit"):
                edit_log = "resourcexresource"
            else:
                edit_log = "unknown"
            summary[category].append(
                {"label": label, "detail": detail, "edit_log": edit_log}
            )
            seen_labels[category].add(dedupe_key)

        return summary

    @method_decorator(user_created_transaction_match, name="dispatch")
    def reverse(self, request: HttpRequest, **kwargs):
        success = False
        response = {"success": success, "data": ""}
        loadid = self.loadid if self.loadid else request.POST.get("loadid", "")

        load_event: LoadEvent = LoadEvent.objects.get(loadid=loadid)
        current_datetimte = datetime.now()
        max_undo_timedelta = timedelta(days=ALLOWED_UNDO_DAYS)
        if load_event.load_end_time + max_undo_timedelta < current_datetimte:
            logger.error(
                f"Load is too old to reverse: loadid={loadid} load_end_time={load_event.load_end_time}, current_datetimte={current_datetimte}, max_undo_timedelta={max_undo_timedelta}"
            )
            response["data"] = _("Load is too old to reverse")
            return response

        try:
            if task_management.check_if_celery_available():
                logger.warning(_("Delegating load reversal to Celery task"))
                tasks.reverse_merge_load.apply_async([loadid])
            else:
                self.reverse_load(loadid)
            response["success"] = True
        except Exception as e:
            response["data"] = str(e)
            logger.error(e)
        logger.warning(response)
        return response

    def _refresh_geometry_cache(self, loadid: str):
        # Rebuild derived map rows from the current state of logged spatial tiles.
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT refresh_tile_geojson_geometries(t.tileid)
                   FROM tiles t
                   JOIN (
                       SELECT DISTINCT NULLIF(tileinstanceid, '')::uuid AS tileid
                       FROM edit_log WHERE transactionid = %s
                   ) changed ON changed.tileid = t.tileid
                   WHERE EXISTS (
                       SELECT 1 FROM nodes n WHERE n.nodegroupid = t.nodegroupid
                       AND n.datatype = 'geojson-feature-collection'
                   )""",
                (loadid,),
            )

    def _changed_resource_ids(self, loadid: str) -> set[str]:
        """Ids of every resource the load's edit log touched, without loading the logged snapshots."""
        resource_ids = {
            str(resource_id)
            for resource_id in EditLog.objects.filter(transactionid=loadid)
            .values_list("resourceinstanceid", flat=True)
            .distinct()
            if resource_id
        }
        # Older resource-delete logs have no resourceinstanceid column value.
        for oldvalue in EditLog.objects.filter(
            transactionid=loadid, edittype="delete"
        ).values_list("oldvalue", flat=True):
            resource_ids.update(
                str(resource.pk) for resource in self._deserialize_models(oldvalue)
            )
        return resource_ids

    def _index_resources(self, resource_ids) -> dict[str, list[str]]:
        """Index resources in chunks, as Arches core's bulk indexer does; return their term ids.

        Node types come from the full node table, so a tile value for a node that the published
        graph lacks still indexes. Each graph's published serialized graph is read once and
        shared by its resources; a Resource otherwise keeps a private copy of it (about 1.6 MB
        for the Person graph). Resources are built one chunk at a time, and no instance or
        document is kept once it has been queued, so memory stays flat however many resources
        the merge touched.
        """
        node_datatypes = {
            str(nodeid): datatype
            for nodeid, datatype in Node.objects.values_list("nodeid", "datatype")
        }
        descriptors = models.FunctionXGraph.objects.filter(
            function__functiontype="primarydescriptors"
        ).select_related("function")
        # As in Resource.index(): an index that asks for it is updated by Celery when it runs.
        configured = getattr(settings, "ELASTICSEARCH_CUSTOM_INDEXES", [])
        queued_indexes = [
            index for index in configured if index.get("should_update_asynchronously")
        ]
        if queued_indexes and not task_management.check_if_celery_available():
            queued_indexes = []
        custom_indexes = [
            import_class_from_string(index["module"])(index["name"])
            for index in configured
            if index not in queued_indexes
        ]
        serialized_graphs = {}
        current_terms = {}
        queue = []

        def flush():
            if queue:
                # Raises on any failed item, unlike se.bulk_index, which only logs a warning.
                es_bulk(se.es, queue)
                queue.clear()

        ordered = sorted(resource_ids)
        for start in range(0, len(ordered), INDEX_CHUNK_SIZE):
            chunk = (
                Resource.objects.filter(pk__in=ordered[start : start + INDEX_CHUNK_SIZE])
                .select_related("graph")
                .prefetch_related(
                    Prefetch("tilemodel_set", to_attr="prefetched_tiles"),
                    Prefetch(
                        "graph__functionxgraph_set",
                        queryset=descriptors,
                        to_attr="descriptor_function",
                    ),
                )
            )
            for resource in chunk.iterator(chunk_size=INDEX_CHUNK_SIZE):
                resource.tiles = resource.prefetched_tiles
                resource.descriptor_function = resource.graph.descriptor_function
                resource.set_node_datatypes(node_datatypes)
                graph_id = str(resource.graph_id)
                if graph_id not in serialized_graphs:
                    published = resource.graph.get_published_graph()
                    serialized_graphs[graph_id] = (
                        published.serialized_graph if published else None
                    )
                resource.set_serialized_graph(serialized_graphs[graph_id])
                resource.save_descriptors()
                document, terms = resource.get_documents_to_index(
                    fetchTiles=False,
                    datatype_factory=self.datatype_factory,
                    node_datatypes=node_datatypes,
                )
                queue.append(se.create_bulk_item(
                    index=RESOURCES_INDEX, id=document["resourceinstanceid"], data=document
                ))
                queue.extend(
                    se.create_bulk_item(index=TERMS_INDEX, id=term["_id"], data=term["_source"])
                    for term in terms
                )
                current_terms[str(resource.pk)] = [term["_id"] for term in terms]
                for es_index in custom_indexes:
                    doc, doc_id = es_index.get_documents_to_index(resource, document["tiles"])
                    es_index.index_document(document=doc, id=doc_id)
                for index in queued_indexes:
                    index_resource.apply_async([
                        index["module"],
                        index["name"],
                        resource.pk,
                        [tile.pk for tile in document["tiles"]],
                    ])
                if len(queue) >= INDEX_CHUNK_SIZE:
                    flush()
            flush()
        return current_terms

    def _refresh_resource_indexes(self, loadid: str):
        resource_ids = self._changed_resource_ids(loadid)
        if not resource_ids:
            return

        current_terms = self._index_resources(resource_ids)
        # Make transferred terms visible under their new owner before cleanup.
        se.refresh(index=f"{RESOURCES_INDEX},{TERMS_INDEX}")
        for resource_id, term_ids in current_terms.items():
            se.delete(index=TERMS_INDEX, query={"query": {"bool": {
                "filter": [{"term": {"resourceinstanceid": resource_id}}],
                "must_not": [{"ids": {"values": term_ids}}],
            }}})
        for resource_id in sorted(resource_ids - current_terms.keys()):
            Resource().delete_index(resourceinstanceid=resource_id)
        se.refresh(index=f"{RESOURCES_INDEX},{TERMS_INDEX}")

    def reverse_load(self, loadid: str):
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    """UPDATE load_event SET status = %s WHERE loadid = %s""",
                    ("reversing", loadid),
                )
                resources_changed_count = self.reverse_edit_log_entries(loadid)
                self._refresh_geometry_cache(loadid)
                cursor.execute(
                    """UPDATE load_event SET status = %s WHERE loadid = %s""",
                    ("unindexed", loadid),
                )
            self._refresh_resource_indexes(loadid)
        except Exception as exc:
            # Record refusal after rollback, preserving the actual merge/index state.
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE load_event SET error_message = %s WHERE loadid = %s",
                    (str(exc), loadid),
                )
            raise
        with connection.cursor() as cursor:
            cursor.execute(
                """UPDATE load_event SET status = %s, error_message = '', load_details = load_details::jsonb || ('{"resources_removed":' || %s || '}')::jsonb WHERE loadid = %s""",
                ("unloaded", resources_changed_count, loadid),
            )

    @staticmethod
    def _reverse_snapshot_value(before, after, current):
        from copy import deepcopy

        conflict = (
            "Cannot unload merge: a value changed after this merge; review later edits"
        )
        if before == after or current == before:
            return deepcopy(current)
        if current == after:
            return deepcopy(before)
        if all(isinstance(value, dict) for value in (before, after, current)):
            result = deepcopy(current)
            missing = object()
            for key in before.keys() | after.keys():
                old, new, now = (
                    value.get(key, missing) for value in (before, after, current)
                )
                if old == new:
                    continue
                if old is missing:
                    if now is not missing and now != new:
                        raise ValueError(conflict)
                    result.pop(key, None)
                elif new is missing:
                    if now is not missing and now is not None and now != old:
                        raise ValueError(conflict)
                    result[key] = deepcopy(old)
                else:
                    if now is missing:
                        # Arches logs cleared tile keys as null but saves them absent.
                        if new is not None:
                            raise ValueError(conflict)
                        now = None
                    result[key] = Resourcesmerge._reverse_snapshot_value(old, new, now)
            return result
        if all(isinstance(value, list) for value in (before, after, current)):
            maps = []
            for values in (before, after, current):
                if any(
                    not isinstance(v, dict) or not v.get("resourceXresourceId")
                    for v in values
                ):
                    raise ValueError(conflict)
                indexed = {v["resourceXresourceId"]: v for v in values}
                if len(indexed) != len(values):
                    raise ValueError(conflict)
                maps.append(indexed)
            old, new, now = maps
            # Stable relationship IDs distinguish independent edits in the same list.
            if list(old) != list(new):
                raise ValueError(conflict)
            if any(key not in now and old[key] != new[key] for key in old):
                raise ValueError(conflict)
            restored_values = []
            for value in current:
                relationship_id = value["resourceXresourceId"]
                if relationship_id in old:
                    restored = Resourcesmerge._reverse_snapshot_value(
                        old[relationship_id], new[relationship_id], value
                    )
                else:
                    restored = deepcopy(value)
                restored_values.append(restored)
            return restored_values
        raise ValueError(conflict)

    def _reverse_snapshot(self, edit_log, original=None):
        before = json.loads(edit_log.oldvalue)
        if not before and original is None:
            return None
        if len(before) != 1 or not before[0].get("pk") or (
            original is not None and str(before[0]["pk"]) != str(original.pk)
        ):
            raise ValueError("Cannot unload merge: inconsistent edit snapshots")
        model = original.__class__ if original is not None else apps.get_model(before[0]["model"])._meta.concrete_model
        current = model.objects.select_for_update().filter(pk=before[0]["pk"]).first()
        record = json.loads(self._serialize_obj(current))[0] if current is not None else None
        if edit_log.edittype in ("delete", "tile delete", "resourcexresource delete"):
            if record is not None and record["fields"] != before[0]["fields"]:
                raise ValueError("Cannot unload merge: a deleted object changed after this merge; review later edits")
            return edit_log.oldvalue
        if not edit_log.newvalue or current is None:
            raise ValueError("Cannot unload merge: missing post-merge snapshot or edited object; review edit history")
        after = json.loads(edit_log.newvalue)
        if len(after) != 1 or any(before[0][key] != after[0][key] for key in ("model", "pk")):
            raise ValueError("Cannot unload merge: inconsistent edit snapshots")
        original_fields = before[0]["fields"]
        before[0]["fields"] = self._reverse_snapshot_value(original_fields, after[0]["fields"], record["fields"])
        automatic = {"modified"} if edit_log.edittype == "resourcexresource edit" else set()
        if automatic and {k: v for k, v in record["fields"].items() if k not in automatic} == {k: v for k, v in after[0]["fields"].items() if k not in automatic}:
            # Save-time timestamps are assigned after the edit snapshot is recorded.
            for key in automatic & original_fields.keys():
                before[0]["fields"][key] = original_fields[key]
        return json.dumps(before)

    @transaction.atomic()
    def reverse_edit_log_entries(self, transaction_id: str):
        transaction_changes = (
            EditLog.objects.filter(transactionid=transaction_id)
            .order_by("-timestamp")
            .all()
        )
        number_of_db_changes = 0
        for edit_log in transaction_changes:
            if edit_log.edittype not in (
                "delete",
                "tile edit",
                "tile delete",
                "resourcexresource edit",
                "resourcexresource delete",
            ):
                continue

            snapshot = self._reverse_snapshot(edit_log)
            if snapshot is None:
                continue
            for restored in serializers.deserialize("json", snapshot):
                restored.save()
            number_of_db_changes += 1

        return number_of_db_changes

    def _get_tile_data(self, tile: Tile) -> dict[str, Any]:
        return tile.data or {}

    def _share_graph(self, tiles) -> list[Tile]:
        """The tiles as a list, sharing one serialized graph per graph.

        Each Tile parses its own copy of the published graph (about 1.6 MB for Person).
        A queryset builds every Tile before yielding the first, so it is iterated and
        each copy is swapped for the shared one as soon as its tile is built.
        """
        shared = self.__dict__.setdefault("_shared_graphs", {})
        result = []
        for tile in tiles.iterator() if hasattr(tiles, "iterator") else tiles:
            graph = getattr(tile, "serialized_graph", None)
            if graph:
                tile.serialized_graph = shared.setdefault(str(graph.get("graphid")), graph)
            result.append(tile)
        return result

    @staticmethod
    def _rxr_value(rxr, field: str) -> str | None:
        """Id of a relationship row's related object, or None when unset.

        Rows made in the Related Resources manager have no tile and no node.
        """
        value = getattr(rxr, f"{field}_id", None)
        if value is None:
            value = getattr(rxr, field, None)
        if value is None:
            return None
        return str(getattr(value, "pk", getattr(value, "tileid", value)))

    @staticmethod
    def _rxr_nodegroup_id(rxr) -> str | None:
        node = getattr(rxr, RXR_NODE_FIELD, None)
        return str(node.nodegroup_id) if node is not None else None

    def _internal_links(self, members: list[str], excluded=()) -> dict[str, dict]:
        """Relationship rows between two resources of the merge cluster, found before any change.

        Rows held by excluded tiles are left out: those tiles are deleted, not merged.
        """
        members = set(map(str, members))
        excluded = set(map(str, excluded or ()))
        links = {}
        for member in members:
            for rxr in ResourceXResource.objects.filter(**{RXR_FROM_FIELD: member}):
                target = self._rxr_value(rxr, RXR_TO_FIELD)
                tile = self._rxr_value(rxr, RXR_TILE_FIELD)
                if target in members and tile not in excluded:
                    links[str(rxr.resourcexid)] = {
                        "relationship": str(rxr.resourcexid), "from": member, "to": target, "tile": tile,
                        "tileWillBeDeleted": self._link_empties_required_node(rxr, tile, members),
                    }
        return links

    def _link_empties_required_node(self, rxr, tile_id: str | None, members: set[str]) -> bool:
        """True when dropping internal links leaves this link's required node empty.

        _drop_internal_links then deletes the tile, so the preview says so.
        """
        node_id = self._rxr_value(rxr, RXR_NODE_FIELD)
        if tile_id is None or node_id is None or not getattr(self.get_node(node_id), "isrequired", False):
            return False
        holder = next(iter(Tile.objects.filter(tileid=tile_id)), None)
        refs = _resource_references(self._get_tile_data(holder).get(node_id)) if holder else []
        return bool(refs) and all(str(ref.get("resourceId")) in members for ref in refs)

    def _drop_internal_links(self, base_resource: str, links: dict[str, dict]):
        """After the merge every internal link points base -> base; remove it (logged, so undo restores it)."""
        self._dropped_internal_links = []
        removed = set()
        # The report records what happened (tileDeleted), not the preview's prediction.
        links = {relid: {k: v for k, v in link.items() if k != "tileWillBeDeleted"}
                 for relid, link in links.items()}
        for rxr in list(ResourceXResource.objects.filter(**{RXR_FROM_FIELD: base_resource})):
            relid = str(rxr.resourcexid)
            if relid not in links or relid in removed:
                continue
            # Links made in the Related Resources manager have no tile: only the row is removed.
            tile_id = self._rxr_value(rxr, RXR_TILE_FIELD)
            tile = next(iter(Tile.objects.filter(tileid=tile_id)), None) if tile_id else None
            data = dict(self._get_tile_data(tile)) if tile else {}
            nodes = []
            required_emptied = False
            for key, value in data.items():
                # A resource-instance value may be a list of references or a single reference.
                refs = value if isinstance(value, list) else [value]
                kept = [v for v in refs if not (isinstance(v, dict) and str(v.get("resourceXresourceId")) == relid)]
                if len(kept) == len(refs):
                    continue
                data[key] = (kept or None) if isinstance(value, list) else None
                nodes.append(key)
                if data[key] is None and getattr(self.get_node(key), "isrequired", False):
                    required_emptied = True
            entry = {**links[relid], "baseTile": str(tile.tileid) if tile else None}
            if required_emptied:
                # A required node must not be left empty: the whole tile goes, logged for undo.
                also_removed = [r for r in self._delete_tile_tree(tile, removed) if r != relid]
                # Links to other resources held by the deleted tiles are listed with it.
                outside = [r for r in also_removed if r not in links]
                extra = {"tileDeleted": True, **({"removedWithTile": outside} if outside else {})}
                for key in nodes:
                    self._dropped_internal_links.append({**entry, "nodeId": key, **extra})
                for other in also_removed:
                    if other in links:
                        self._dropped_internal_links.append(
                            {**links[other], "nodeId": None, "baseTile": entry["baseTile"], "tileDeleted": True})
                continue
            if nodes:
                tile.data = data
                self._tile_save(tile)
            for key in nodes or [None]:
                self._dropped_internal_links.append({**entry, "nodeId": key})
            self._resource_x_resource_delete(rxr)
            removed.add(relid)

    def _delete_tile_tree(self, tile, removed: set) -> list[str]:
        """Delete a tile, its child tiles and their relationship rows, each logged.

        Deleting the tile alone would cascade to these rows without an edit log,
        and undo could not restore them. Returns the relationship ids removed.
        """
        deleted = []
        for child in Tile.objects.filter(parenttile_id=tile.tileid):
            deleted.extend(self._delete_tile_tree(child, removed))
        for rxr in ResourceXResource.objects.filter(**{RXR_TILE_FIELD: tile.tileid}):
            relid = str(rxr.resourcexid)
            if relid not in removed:
                self._resource_x_resource_delete(rxr)
                removed.add(relid)
                deleted.append(relid)
        self._tile_delete(tile)
        return deleted

    def _validate_incoming_references(self, base_resource: str, merge_resources: list[str]):
        sources = set(map(str, merge_resources))
        if not sources:
            return
        incoming = ResourceXResource.objects.filter(
            **{f"{RXR_TO_FIELD}__in": [base_resource, *merge_resources]}
        )
        rows = {
            str(row[0]): tuple(map(str, row[1:]))
            for row in incoming.values_list(
                "pk", RXR_TILE_FIELD, RXR_FROM_FIELD, RXR_TO_FIELD, RXR_NODE_FIELD
            )
        }
        # Discover unbacked references independently of relationship rows.
        tiles = models.TileModel.objects.filter(
            tileid__in=incoming.values_list(RXR_TILE_FIELD, flat=True)
        ).union(models.TileModel.objects.extra(
            where=["jsonb_path_query_array(tiledata, '$.*.resourceId') ?| %s::text[]"],
            params=[sorted(sources)],
        ))
        seen = set()
        for tile in tiles.iterator(chunk_size=200):
            while tile is not None and str(tile.tileid) not in seen:
                seen.add(str(tile.tileid))
                for nodeid, value in self._get_tile_data(tile).items():
                    for reference in _resource_references(value):
                        target = str(reference["resourceId"])
                        if target not in sources:
                            continue
                        expected = (str(tile.tileid), str(tile.resourceinstance_id), target, str(nodeid))
                        if rows.get(str(reference.get("resourceXresourceId"))) != expected:
                            raise ValueError(
                                f"Cannot merge: reference in tile {tile.tileid} "
                                f"(node {nodeid}, target {target}) has a missing or "
                                "inconsistent relationship row. Repair the reference before merging."
                            )
                tile = tile.parenttile if tile.parenttile_id and str(tile.parenttile_id) not in seen else None

    def _get_preview_node_order(self, nodegroup: NodeGroup) -> list[str]:
        nodegroup_key = str(nodegroup.nodegroupid)
        if nodegroup_key in self._preview_node_order_cache:
            return self._preview_node_order_cache[nodegroup_key]

        nodes = Node.objects.filter(nodegroup=nodegroup)
        ordered_node_ids = [
            str(node.nodeid)
            for node in sorted(
                (node for node in nodes if node.sortorder is not None),
                key=lambda node: (node.sortorder, str(node.nodeid)),
            )
        ]
        self._preview_node_order_cache[nodegroup_key] = ordered_node_ids
        return ordered_node_ids

    def _get_ordered_tile_data_items(self, tile: Tile) -> list[tuple[str, Any]]:
        tile_data = self._get_tile_data(tile)
        ordered_items: list[tuple[str, Any]] = []

        tile_items = [(str(nodeid), value) for nodeid, value in tile_data.items()]
        if not tile_items:
            return ordered_items

        ordered_node_ids = self._get_preview_node_order(tile.nodegroup)
        tile_item_lookup = {nodeid: value for nodeid, value in tile_items}
        tile_node_ids = [nodeid for nodeid, _ in tile_items]

        preview_node_ids = [
            nodeid for nodeid in ordered_node_ids if nodeid in tile_item_lookup
        ]
        preview_node_ids.extend(
            nodeid for nodeid in tile_node_ids if nodeid not in preview_node_ids
        )

        for nodeid in preview_node_ids:
            ordered_items.append((nodeid, tile_item_lookup[nodeid]))

        return ordered_items

    def _get_nodegroup_preview_meta(self, node_group_id: str) -> dict[str, Any]:
        node_group_key = str(node_group_id)
        if node_group_key in self._preview_nodegroup_meta_cache:
            return self._preview_nodegroup_meta_cache[node_group_key]

        nodegroup = NodeGroup.objects.get(pk=node_group_key)
        nodegroup_node = self.get_node(nodegroup.nodegroupid)
        graph_ = models.GraphModel.objects.get(pk=nodegroup_node.graph_id)
        branch_name = "-" if graph_.isresource else graph_.name

        card = CardModel.objects.filter(nodegroup_id=nodegroup.nodegroupid).first()
        card_name = str(card.name) if card and card.name else None
        card_sortorder = card.sortorder if card else None

        nodes = list(Node.objects.filter(nodegroup=nodegroup))
        if not card_name:
            for node in nodes:
                card_x_node_widgets = CardXNodeXWidget.objects.filter(node=node)
                if not card_x_node_widgets.exists():
                    continue

                for widget in card_x_node_widgets:
                    widget_card: CardModel = widget.card
                    if widget_card and widget_card.name:
                        card_name = str(widget_card.name)
                        break
                if card_name:
                    break

        meta = {
            "nodegroup": nodegroup,
            "graph_id": str(graph_.graphid),
            "branch_name": branch_name,
            "card_name": card_name or node_group_key,
            "card_sortorder": card_sortorder,
        }
        self._preview_nodegroup_meta_cache[node_group_key] = meta
        return meta

    def _get_graph_card_display_order(self, graph_id: str) -> dict[str, int]:
        graph_key = str(graph_id)
        if graph_key in self._preview_graph_card_order_cache:
            return self._preview_graph_card_order_cache[graph_key]

        cards = list(
            CardModel.objects.filter(graph_id=graph_key).order_by("sortorder", "cardid")
        )
        nodegroups = {
            str(nodegroup.nodegroupid): nodegroup
            for nodegroup in NodeGroup.objects.filter(
                nodegroupid__in=[card.nodegroup_id for card in cards]
            )
        }
        cards_by_parent: dict[str | None, list[CardModel]] = {}

        for card in cards:
            nodegroup = nodegroups.get(str(card.nodegroup_id))
            parent_nodegroup_id = (
                str(nodegroup.parentnodegroup_id)
                if nodegroup and nodegroup.parentnodegroup_id
                else None
            )
            cards_by_parent.setdefault(parent_nodegroup_id, []).append(card)

        nodegroup_order: dict[str, int] = {}

        def walk(parent_nodegroup_id: str | None):
            for card in cards_by_parent.get(parent_nodegroup_id, []):
                nodegroup_id = str(card.nodegroup_id)
                if nodegroup_id not in nodegroup_order:
                    nodegroup_order[nodegroup_id] = len(nodegroup_order)
                walk(nodegroup_id)

        walk(None)

        self._preview_graph_card_order_cache[graph_key] = nodegroup_order
        return nodegroup_order

    def _get_nodegroup_preview_sort_key(self, node_group_id: str) -> tuple[Any, ...]:
        meta = self._get_nodegroup_preview_meta(node_group_id)
        nodegroup_order = self._get_graph_card_display_order(meta["graph_id"])
        display_index = nodegroup_order.get(str(node_group_id))
        card_sortorder = meta["card_sortorder"]
        return (
            display_index is None,
            display_index if display_index is not None else float("inf"),
            card_sortorder is None,
            card_sortorder if card_sortorder is not None else float("inf"),
            str(meta["card_name"]).lower(),
            str(node_group_id),
        )

    def _has_distinct_single_reference(
        self, base_tile: Tile, merge_tile: Tile, keys: list[str]
    ) -> bool:
        base_info = self._get_tile_data(base_tile)
        merge_info = self._get_tile_data(merge_tile)

        for key in keys:
            base_value = base_info.get(key)
            merge_value = merge_info.get(key)
            if not isinstance(base_value, list) or not isinstance(merge_value, list):
                continue

            base_ids = {
                item.get("resourceId")
                for item in base_value
                if isinstance(item, dict) and "resourceId" in item
            }
            merge_ids = {
                item.get("resourceId")
                for item in merge_value
                if isinstance(item, dict) and "resourceId" in item
            }

            if len(base_ids) == 1 and len(merge_ids) == 1 and base_ids != merge_ids:
                return True

        return False

    def check_if_values_contain_string_value(self, values: list[Tile], keys: list[str]):
        key_of_string_value: str | None = None

        for value in values:
            info = self._get_tile_data(value)

            for key in keys:
                if key_of_string_value:
                    break

                val = info.get(key)

                if val is None:
                    continue

                if isinstance(val, dict):
                    if "en" in val:
                        key_of_string_value = key
                        break

        return key_of_string_value

    def all_list_reference(self, keys: list[str], base: Tile) -> list[str]:
        info = self._get_tile_data(base)
        return [
            item["resourceId"]
            for key in keys
            for item in _list_values(info.get(key))
            if isinstance(item, dict) and "resourceId" in item
        ]

    def check_for_same_information_preview(
        self,
        value: Tile,
        matching_tiles: list[Tile],
        keys: list[str],
        source_references_id: str,
        flag_label: bool = False,
        order: int | None = None,
        baseId: str | None = None,
    ):

        info = self._get_tile_data(value)
        important_value = None
        added_resources = []
        removed_resources = []
        added_reference_tileid = []
        merged_reference_tileid = []

        # extract datatype from tiles table
        with connection.cursor() as cursor:
            cursor.execute(
                """select datatype
                   from tiles join nodes on nodes.nodeid=tiles.nodegroupid
                   where tileid= %s;
                   """,
                (value.tileid,),
            )

            rows = cursor.fetchall()
        data_type = rows[0] if rows else None

        if len(matching_tiles) == 1 and not flag_label:
            base = matching_tiles[0]
            mergeBaseResource = self._get_tile_data(base)
            for key in keys:
                if isinstance(info.get(key), list) and info[key]:
                    mergeBaseResource[key] = _list_values(mergeBaseResource.get(key))
            listReference = self.all_list_reference(keys, base)
            should_delete = True
            for key in keys:
                if info[key] is None:
                    continue
                if isinstance(info[key], list):
                    for infoTiledata in info[key]:
                        if "resourceId" in infoTiledata:
                            if infoTiledata["resourceId"] not in listReference:
                                should_delete = False
                                if baseId is None:
                                    return (
                                        added_resources,
                                        removed_resources,
                                        added_reference_tileid,
                                        merged_reference_tileid,
                                    )
                                mergeBaseResource[key].append(infoTiledata)
                                if key == source_references_id:
                                    added_reference_tileid.append(
                                        infoTiledata["resourceId"]
                                    )
                                added_resources.append(str(value.tileid))
                            else:
                                if key == source_references_id:
                                    merged_reference_tileid.append(
                                        infoTiledata["resourceId"]
                                    )
                        else:
                            if baseId is None:
                                return (
                                    added_resources,
                                    removed_resources,
                                    added_reference_tileid,
                                    merged_reference_tileid,
                                )

                            if infoTiledata not in mergeBaseResource[key]:
                                should_delete = False
                                mergeBaseResource[key].append(infoTiledata)
                                added_resources.append(str(value.tileid))
            if baseId is not None:
                if should_delete:
                    tiles = Tile.objects.filter(tileid=base.tileid)
                    for tile in tiles:
                        tile.resourceinstance = Resource.objects.get(pk=baseId)

                        added_resources.append(str(tile.tileid))
                else:
                    for tile in Tile.objects.filter(tileid=value.tileid):
                        removed_resources.append(tile.tileid)

                    for tile in Tile.objects.filter(tileid=base.tileid):
                        tile.data = mergeBaseResource

                        added_resources.append(str(tile.tileid))
        else:
            parent_tile_exists = Tile.objects.filter(tileid=value.tileid).exists()
            tiledata_value = self._get_tile_data(value)
            if parent_tile_exists and flag_label:
                flag_update = False
                for i, info in enumerate(matching_tiles):
                    tiledata_merge = self._get_tile_data(info)

                    for key in keys:
                        if not tiledata_merge.get(key) or not isinstance(
                            tiledata_value[key], list
                        ):
                            continue

                        for tile_data in tiledata_merge[key]:
                            if (
                                "resourceId" not in tile_data
                                or tiledata_value[key] is None
                            ):
                                continue
                            for help_tiledata in tiledata_value[key]:
                                if (
                                    tile_data["resourceId"]
                                    == help_tiledata["resourceId"]
                                ):
                                    flag_update = True
                                    index_value = i
                                    if key == source_references_id:
                                        merged_reference_tileid.append(
                                            tile_data["resourceId"]
                                        )
                                        if (
                                            tile_data["resourceId"]
                                            in added_reference_tileid
                                        ):
                                            added_reference_tileid.remove(
                                                tile_data["resourceId"]
                                            )

                                else:
                                    if key == source_references_id:
                                        added_reference_tileid.append(
                                            help_tiledata["resourceId"]
                                        )

                if data_type and data_type[0] == "concept-list":
                    for i, info in enumerate(matching_tiles):  # base
                        tiledata_merge = self._get_tile_data(info)
                        for key in keys:
                            new_value = set()
                            if tiledata_merge.get(key):
                                if not isinstance(tiledata_merge[key], list):
                                    new_value.add(tiledata_merge[key])
                                else:
                                    for tiledata in tiledata_merge[key]:
                                        new_value.add(tiledata)
                            if tiledata_value.get(key):
                                if not isinstance(tiledata_value[key], list):
                                    new_value.add(tiledata_value[key])
                                    added_resources.append(str(value.tileid))
                                else:
                                    for tiledata in tiledata_value[key]:  # merge
                                        new_value.add(tiledata)
                                    added_resources.append(str(value.tileid))
                            new_value = list(new_value)
                            if (
                                not isinstance(tiledata_merge[key], list)
                                and not isinstance(tiledata_value[key], list)
                                and len(new_value) == 1
                            ):
                                tiledata_merge[key] = new_value[0]
                            elif (
                                not isinstance(tiledata_merge[key], list)
                                and not isinstance(tiledata_value[key], list)
                                and len(new_value) == 0
                            ):
                                tiledata_merge[key] = tiledata_merge[key]
                            else:
                                tiledata_merge[key] = new_value

                        for tile in Tile.objects.filter(
                            tileid=matching_tiles[i].tileid
                        ):
                            tile.data = tiledata_merge
                            added_resources.append(str(tile.tileid))

                else:
                    if not flag_update:
                        for tile in Tile.objects.filter(tileid=value.tileid):
                            tile.resourceinstance = Resource.objects.get(pk=baseId)

                            added_resources.append(str(tile.tileid))
                    else:
                        self._uri_tile_replacements[str(value.tileid)] = matching_tiles[index_value]
                        tiledata_merge = self._get_tile_data(
                            matching_tiles[index_value]
                        )
                        for key in keys:
                            list_info = []
                            if tiledata_merge[key] is None:
                                continue
                            if isinstance(tiledata_merge[key], list):
                                for info_tiledata in tiledata_merge[key]:
                                    if "resourceId" in info_tiledata:
                                        list_info.append(info_tiledata["resourceId"])
                                for info_tiledata in tiledata_value[key]:
                                    if "resourceId" in info_tiledata:
                                        if info_tiledata["resourceId"] not in list_info:
                                            tiledata_merge[key].append(info_tiledata)

                                            if key == source_references_id:
                                                added_reference_tileid.append(
                                                    info_tiledata["resourceId"]
                                                )
                                            added_resources.append(value.tileid)
                                        else:
                                            if key == source_references_id:
                                                merged_reference_tileid.append(
                                                    info_tiledata["resourceId"]
                                                )
                                                if (
                                                    info_tiledata["resourceId"]
                                                    in added_reference_tileid
                                                ):
                                                    added_reference_tileid.remove(
                                                        info_tiledata["resourceId"]
                                                    )

                                    elif info_tiledata not in tiledata_merge[key]:
                                        tiledata_merge[key].append(info_tiledata)
                                        if key == source_references_id:
                                            for infoTiledata in info_tiledata:
                                                added_reference_tileid.append(
                                                    infoTiledata["resourceId"]
                                                )
                                        added_resources.append(value.tileid)
                            elif (
                                tiledata_merge[key] is None
                                and tiledata_value[key] is not None
                            ):
                                tiledata_merge[key] = tiledata_value[key]
                                if key == source_references_id:
                                    for infoTiledata in info_tiledata:
                                        added_reference_tileid.append(
                                            infoTiledata["resourceId"]
                                        )
                                added_resources.append(str(value.tileid))

                        for tile in Tile.objects.filter(tileid=value.tileid):
                            tile.parenttile = matching_tiles[index_value]
                            added_resources.append(str(tile.tileid))

                        for tile in Tile.objects.filter(
                            tileid=matching_tiles[index_value].tileid
                        ):
                            tile.data = tiledata_merge
                            added_resources.append(str(tile.tileid))

            else:
                flag = False
                listReference: list[str] = []
                for i, infoTiledata in enumerate(matching_tiles):
                    if not self._get_tile_data(infoTiledata):
                        if baseId is None:
                            (
                                added_resources,
                                removed_resources,
                                added_reference_tileid,
                                merged_reference_tileid,
                            )
                        else:
                            flag = True
                    else:
                        listReference.extend(
                            self.all_list_reference(keys, infoTiledata)
                        )
                        important_value = i
                        if listReference == []:
                            if baseId is None:
                                (
                                    added_resources,
                                    removed_resources,
                                    added_reference_tileid,
                                    merged_reference_tileid,
                                )
                        else:
                            if baseId is None:
                                (
                                    added_resources,
                                    removed_resources,
                                    added_reference_tileid,
                                    merged_reference_tileid,
                                )
                if info and important_value is not None:
                    mergesTiledata = self._get_tile_data(
                        matching_tiles[important_value]
                    )
                    for resource in info[keys[0]]:
                        if flag:
                            if "resourceId" not in resource:
                                continue

                            if resource["resourceId"] not in listReference:
                                if baseId is None:
                                    (
                                        added_resources,
                                        removed_resources,
                                        added_reference_tileid,
                                        merged_reference_tileid,
                                    )

                                mergesTiledata[keys[0]].append(resource)
                                added_resources.append(value.tileid)

                        else:
                            if "resourceId" not in resource:
                                continue
                            if resource["resourceId"] not in listReference:
                                if baseId is None:
                                    (
                                        added_resources,
                                        removed_resources,
                                        added_reference_tileid,
                                        merged_reference_tileid,
                                    )
                                for tile in Tile.objects.filter(tileid=value.tileid):
                                    tile.sortorder = order
                                    tile.resourceinstance = Resource.objects.get(
                                        pk=baseId
                                    )

                    if flag:
                        for tile in Tile.objects.filter(
                            tileid=matching_tiles[important_value].tileid
                        ):
                            tile.data = mergesTiledata
                            added_resources.append(tile.tileid)

        if baseId is None:
            return (
                added_resources,
                removed_resources,
                added_reference_tileid,
                merged_reference_tileid,
            )
        return (
            added_resources,
            removed_resources,
            added_reference_tileid,
            merged_reference_tileid,
        )

    def check_for_same_information(
        self,
        value: Tile,
        matching_tiles: list[Tile],
        keys: list[str],
        flag_label: bool = False,
        order: int | None = None,
        baseId: str | None = None,
    ):

        info = self._get_tile_data(value)
        important_value = None

        # extract datatype from tiles table
        with connection.cursor() as cursor:
            cursor.execute(
                """select datatype
                   from tiles join nodes on nodes.nodeid=tiles.nodegroupid
                   where tileid= %s;
                   """,
                (value.tileid,),
            )

            rows = cursor.fetchall()
        data_type = rows[0] if rows else None

        if len(matching_tiles) == 1 and not flag_label:
            base = matching_tiles[0]
            mergeBaseResource = self._get_tile_data(base)
            for key in keys:
                if isinstance(info.get(key), list) and info[key]:
                    mergeBaseResource[key] = _list_values(mergeBaseResource.get(key))
            listReference = self.all_list_reference(keys, base)
            should_delete = True
            for key in keys:
                if info[key] is None:
                    continue
                if isinstance(info[key], list):
                    for infoTiledata in info[key]:
                        if "resourceId" in infoTiledata:
                            if infoTiledata["resourceId"] not in listReference:
                                should_delete = False
                                if baseId is None:
                                    return True

                                for (
                                    resource_x_resource
                                ) in ResourceXResource.objects.filter(
                                    resourcexid=infoTiledata["resourceXresourceId"]
                                ):
                                    setattr(
                                        resource_x_resource,
                                        RXR_FROM_FIELD,
                                        Resource.objects.get(pk=baseId),
                                    )
                                    setattr(resource_x_resource, RXR_TILE_FIELD, base)
                                    self._resource_x_resource_save(resource_x_resource)

                                mergeBaseResource[key].append(infoTiledata)
                        else:
                            if baseId is None:
                                return True

                            if infoTiledata not in mergeBaseResource[key]:
                                should_delete = False
                                mergeBaseResource[key].append(infoTiledata)
            if baseId is not None:
                if should_delete:
                    tiles = Tile.objects.filter(tileid=base.tileid)
                    for tile in tiles:
                        tile.resourceinstance = Resource.objects.get(pk=baseId)
                        self._tile_save(tile)
                else:
                    for rxr in ResourceXResource.objects.filter(
                        **{RXR_TILE_FIELD: value.tileid}
                    ):
                        self._resource_x_resource_delete(rxr)

                    for tile in Tile.objects.filter(tileid=value.tileid):
                        self._tile_delete(tile)

                    for tile in Tile.objects.filter(tileid=base.tileid):
                        tile.data = mergeBaseResource
                        self._tile_save(tile)
        else:
            parent_tile_exists = Tile.objects.filter(tileid=value.tileid).exists()
            tiledata_value = self._get_tile_data(value)
            if parent_tile_exists and flag_label:
                flag_update = False
                for i, info in enumerate(matching_tiles):
                    tiledata_merge = self._get_tile_data(info)
                    for key in keys:
                        if not tiledata_merge.get(key) or not isinstance(
                            tiledata_value[key], list
                        ):
                            continue

                        for tile_data in tiledata_merge[key]:
                            if (
                                "resourceId" not in tile_data
                                or tiledata_value[key] is None
                            ):
                                continue
                            for help_tiledata in tiledata_value[key]:
                                if (
                                    tile_data["resourceId"]
                                    == help_tiledata["resourceId"]
                                ):
                                    flag_update = True
                                    index_value = i

                if data_type and data_type[0] == "concept-list":
                    for i, info in enumerate(matching_tiles):  # base
                        tiledata_merge = self._get_tile_data(info)
                        for key in keys:
                            new_value = set()
                            if tiledata_merge.get(key):
                                if not isinstance(tiledata_merge[key], list):
                                    new_value.add(tiledata_merge[key])
                                else:
                                    for tiledata in tiledata_merge[key]:
                                        new_value.add(tiledata)
                            if tiledata_value.get(key):
                                if not isinstance(tiledata_value[key], list):
                                    new_value.add(tiledata_value[key])
                                else:
                                    for tiledata in tiledata_value[key]:  # merge
                                        new_value.add(tiledata)
                            new_value = list(new_value)
                            if (
                                not isinstance(tiledata_merge[key], list)
                                and not isinstance(tiledata_value[key], list)
                                and len(new_value) == 1
                            ):
                                tiledata_merge[key] = new_value[0]
                            elif (
                                not isinstance(tiledata_merge[key], list)
                                and not isinstance(tiledata_value[key], list)
                                and len(new_value) == 0
                            ):
                                tiledata_merge[key] = tiledata_merge[key]
                            else:
                                tiledata_merge[key] = new_value

                        for tile in Tile.objects.filter(
                            tileid=matching_tiles[i].tileid
                        ):
                            tile.data = tiledata_merge
                            self._tile_save(tile)

                else:
                    if not flag_update:
                        for rxr in ResourceXResource.objects.filter(
                            **{RXR_TILE_FIELD: value.tileid}
                        ):
                            setattr(
                                rxr,
                                RXR_FROM_FIELD,
                                Resource.objects.get(pk=baseId),
                            )
                            self._resource_x_resource_save(rxr)

                        for tile in Tile.objects.filter(tileid=value.tileid):
                            tile.resourceinstance = Resource.objects.get(pk=baseId)
                            self._tile_save(tile)
                    else:
                        self._uri_tile_replacements[str(value.tileid)] = matching_tiles[index_value]
                        tiledata_merge = self._get_tile_data(
                            matching_tiles[index_value]
                        )
                        for key in keys:
                            list_info = []
                            if tiledata_merge[key] is None:
                                continue
                            if isinstance(tiledata_merge[key], list):
                                for info_tiledata in tiledata_merge[key]:
                                    if "resourceId" in info_tiledata:
                                        list_info.append(info_tiledata["resourceId"])
                                for info_tiledata in tiledata_value[key]:
                                    if "resourceId" in info_tiledata:
                                        if info_tiledata["resourceId"] not in list_info:
                                            tiledata_merge[key].append(info_tiledata)
                                            for rxr in ResourceXResource.objects.filter(
                                                resourcexid=info_tiledata[
                                                    "resourceXresourceId"
                                                ]
                                            ):
                                                setattr(
                                                    rxr,
                                                    RXR_FROM_FIELD,
                                                    Resource.objects.get(pk=baseId),
                                                )
                                                setattr(
                                                    rxr,
                                                    RXR_TILE_FIELD,
                                                    matching_tiles[index_value],
                                                )
                                                self._resource_x_resource_save(rxr)
                                    elif info_tiledata not in tiledata_merge[key]:
                                        tiledata_merge[key].append(info_tiledata)
                            elif (
                                tiledata_merge[key] is None
                                and tiledata_value[key] is not None
                            ):
                                tiledata_merge[key] = tiledata_value[key]
                        for rxr in ResourceXResource.objects.filter(
                            **{RXR_TILE_FIELD: value.tileid}
                        ):
                            self._resource_x_resource_delete(rxr)

                        for tile in Tile.objects.filter(tileid=value.tileid):
                            tile.parenttile = matching_tiles[index_value]
                            self._tile_save(tile)

                        for tile in Tile.objects.filter(
                            tileid=matching_tiles[index_value].tileid
                        ):
                            tile.data = tiledata_merge
                            self._tile_save(tile)

            else:
                flag = False

                listReference: list[str] = []
                for i, infoTiledata in enumerate(matching_tiles):
                    if not self._get_tile_data(infoTiledata):
                        if baseId is None:
                            return False
                        else:
                            flag = True
                    else:
                        listReference.extend(
                            self.all_list_reference(keys, infoTiledata)
                        )
                        important_value = i
                        if listReference == []:
                            if baseId is None:
                                return False
                        else:
                            if baseId is None:
                                return True

                if info and important_value is not None:
                    mergesTiledata = self._get_tile_data(
                        matching_tiles[important_value]
                    )
                    for resource in info[keys[0]]:
                        if flag:
                            if "resourceId" not in resource:
                                continue

                            if resource["resourceId"] not in listReference:
                                if baseId is None:
                                    return True

                                for rxr in ResourceXResource.objects.filter(
                                    resourcexid=resource["resourceXresourceId"]
                                ):
                                    setattr(
                                        rxr,
                                        RXR_FROM_FIELD,
                                        Resource.objects.get(pk=baseId),
                                    )
                                    setattr(
                                        rxr,
                                        RXR_TILE_FIELD,
                                        matching_tiles[important_value],
                                    )
                                    self._resource_x_resource_save(rxr)

                                mergesTiledata[keys[0]].append(resource)

                        else:
                            if "resourceId" not in resource:
                                continue
                            if resource["resourceId"] not in listReference:
                                if baseId is None:
                                    return True
                                for tile in Tile.objects.filter(tileid=value.tileid):
                                    tile.sortorder = order
                                    tile.resourceinstance = Resource.objects.get(
                                        pk=baseId
                                    )

                                for rxr in ResourceXResource.objects.filter(
                                    resourcexid=resource["resourceXresourceId"]
                                ):
                                    setattr(
                                        rxr,
                                        RXR_FROM_FIELD,
                                        Resource.objects.get(pk=baseId),
                                    )
                                    setattr(
                                        rxr,
                                        RXR_TILE_FIELD,
                                        matching_tiles[important_value],
                                    )
                                    self._resource_x_resource_save(rxr)

                    if flag:
                        for tile in Tile.objects.filter(
                            tileid=matching_tiles[important_value].tileid
                        ):
                            tile.data = mergesTiledata
                            self._tile_save(tile)
        if baseId is None:
            return False

    def get_display_values_source_reference(
        self, tile: Tile, node: Node, datatype, added_reference_tileid=None
    ):
        data = datatype.get_tile_data(tile) or {}
        value = data.get(str(node.nodeid))
        if value is not None:
            nodevalue = _resource_references(datatype.get_nodevalues(value))

            items = []
            for resourceXresource in nodevalue:
                try:
                    resourceid = resourceXresource["resourceId"]
                    related_resource = Resource.objects.get(pk=resourceid)
                    displayname = related_resource.displayname()
                    if displayname is None:
                        displayname = "Missing display name"
                    if added_reference_tileid is not None:
                        if resourceid in added_reference_tileid:
                            items.append((displayname, "added"))
                        else:
                            items.append((displayname, "merged"))
                    else:
                        items.append((displayname, resourceid, "unknown"))
                except Resource.DoesNotExist:
                    continue
            return items
        return []

    def _get_widget_label(self, node, nod):
        widget_label = ""
        card_x_node_widgets = CardXNodeXWidget.objects.filter(node=node)
        if card_x_node_widgets.exists():
            for widget in card_x_node_widgets:
                if widget.config:
                    widget_label = widget.config.get("label", "")

        if len(widget_label) == 0:
            widget_label = nod.alias
        return widget_label

    def get_mergeable_nodegroups(self, request: HttpRequest):
        self._summary_card_name_cache = {}
        base_resource: str | None = request.POST.get("resourceBase", None)
        merge_resources: list[str] = request.POST.get("mergeResources", "").split(",")
        user_name = request.user.username

        resource = Resource.objects.get(pk=base_resource)
        graph = Graph.objects.get(graphid=resource.graph_id)

        source_references_id = self._source_reference_nodeid(graph.graphid)

        if not base_resource:
            raise MissingRequiredInputError(
                _("The 'resourceBase' parameter is required.")
            )

        base_resource_graph = Resource.objects.get(pk=base_resource).graph
        base_resource_tiles = self._share_graph(Tile.objects.filter(resourceinstance=base_resource))

        if not base_resource_tiles:
            return {
                "success": True,
                "data": {
                    "info": "No",
                    "info_message": f"The resource with ID {base_resource} does not exist",
                },
            }
        try:
            self._validate_single_cards(base_resource_tiles, merge_resources)
            self._validate_incoming_references(base_resource, merge_resources)
        except ValueError as exc:
            return {"success": True, "data": {"info": "No", "info_message": str(exc)}}
        (
            _,
            _,
            added_tiles,
            merged_tiles,
            dict_counts,
            added_reference_tileid,
            merged_reference_tileid,
        ) = self.calculate_which_added_which_removed(
            base_resource, merge_resources, source_references_id
        )
        kept_base_values, internal_links = self._preview_drops(base_resource, merge_resources)
        kept_nodes = {(kept["sourceTile"], str(kept["nodeId"])) for kept in kept_base_values}
        node_group_ids: set[str] = set()
        tiles_per_nodegroup: dict[str, set[Tile]] = {}
        for merge_resource in merge_resources:
            merge_resource_graph = Resource.objects.get(pk=merge_resource).graph

            if merge_resource_graph != base_resource_graph:
                return {
                    "success": True,
                    "data": {
                        "info": "No",
                        "info_message": f"The resources with IDs {merge_resource} and {base_resource} are from different graphs",
                    },
                }
            merge_resource_tiles = self._share_graph(
                Tile.objects.filter(resourceinstance=merge_resource)
            )
            if not merge_resource_tiles:
                return {
                    "success": True,
                    "data": {
                        "info": "No",
                        "info_message": f"The resource with ID {merge_resource} does not exist",
                    },
                }
            for merge_tile in merge_resource_tiles:
                if str(merge_tile.nodegroup.nodegroupid) not in tiles_per_nodegroup:
                    tiles_per_nodegroup[str(merge_tile.nodegroup.nodegroupid)] = set()

                node_group_ids.add(str(merge_tile.nodegroup.nodegroupid))
                tiles_per_nodegroup[str(merge_tile.nodegroup.nodegroupid)].add(
                    merge_tile
                )

        node_groups_to_return: set[str] = set(node_group_ids).union(
            set(tiles_per_nodegroup.keys())
        )
        node_group_details: list[dict[str, object]] = []
        for node_group_id in sorted(
            node_groups_to_return, key=self._get_nodegroup_preview_sort_key
        ):
            meta = self._get_nodegroup_preview_meta(node_group_id)
            nodegroup = meta["nodegroup"]
            branch_name = meta["branch_name"]
            card_name = meta["card_name"]

            tile_details: list[dict[str, str]] = []
            tile_set = tiles_per_nodegroup.get(str(node_group_id), set())
            for tile in sorted(tile_set, key=lambda t: str(t.tileid)):
                tiledata = []

                for nodeid, _ in self._get_ordered_tile_data_items(tile):
                    node = self.get_node(nodeid)
                    nod = models.Node.objects.get(pk=nodeid)
                    widget_label = self._get_widget_label(node, nod)
                    datatype = self.datatype_factory.get_instance(node.datatype)
                    if nodeid == source_references_id:
                        values = self.get_display_values_source_reference(
                            tile, node, datatype, added_reference_tileid
                        )
                        for value in values:
                            tiledata.append((widget_label, value[0], value[1]))
                    elif (str(tile.tileid), str(nodeid)) in kept_nodes:
                        tiledata.append(
                            (widget_label, datatype.get_display_value(tile, node), "kept_base")
                        )
                    else:
                        tiledata.append(
                            (widget_label, datatype.get_display_value(tile, node))
                        )

                if str(tile.tileid) in added_tiles:
                    status = "added"
                elif str(tile.tileid) in merged_tiles:
                    status = "merged"
                else:
                    status = "Unknown"
                tile_details.append(
                    {
                        "tileId": str(tile.tileid),
                        "parenttileid": str(tile.parenttile.tileid)
                        if tile.parenttile
                        else None,
                        "resourceId": str(tile.resourceinstance.resourceinstanceid),
                        "tiledata": tiledata,
                        "status": status,
                    }
                )

            node_group_details.append(
                {
                    "nodegroupId": str(node_group_id),
                    "name": card_name,
                    "branch_name": branch_name,
                    "tiles": tile_details,
                }
            )
        return {
            "success": True,
            "data": {
                "info": "Yes",
                "data": node_group_details,
                "dict_counts": dict_counts,
                "user_name": user_name,
                "kept_base_values": kept_base_values,
                "internal_links_dropped": internal_links,
            },
        }

    def _preview_drops(self, base_resource: str, merge_resources: list[str], excluded=()):
        """What the merge will drop, for the preview warning: run after the preview pass.

        Single-value conflicts that keep the base value (listed once each), and
        links between the merged resources.
        """
        kept_base_values = []
        for kept in {(k["sourceTile"], k["nodeId"]): k
                     for k in getattr(self, "_kept_base_values", [])}.values():
            node = self.get_node(kept["nodeId"])
            kept_base_values.append({
                **kept,
                "card": self._get_card_label(getattr(node, "nodegroup_id", None)),
                "label": self._get_widget_label(node, node) or kept["node"],
                "keptText": self._preview_text(kept["keptValue"]),
                "droppedText": self._preview_text(kept["droppedValue"]),
            })
        links = self._internal_links([base_resource, *merge_resources], excluded)
        return kept_base_values, list(links.values())

    @staticmethod
    def _preview_text(value: Any, limit: int = 200) -> str:
        """Short readable text of a raw node value for the preview warning."""
        if value in (None, "", [], {}):
            return ""
        if isinstance(value, dict) and all(
            isinstance(leaf, dict) and "value" in leaf for leaf in value.values()
        ):
            # A multilingual string: {"en": {"value": ..., "direction": ...}, ...}
            text = " / ".join(str(leaf["value"]) for leaf in value.values() if leaf.get("value"))
        elif isinstance(value, str):
            text = value
        else:
            text = json.dumps(value, ensure_ascii=False, default=str)
        return text if len(text) <= limit else text[: limit - 1] + "…"

    @staticmethod
    def _excluded_tile_ids(value) -> list[str]:
        """Excluded tile ids as a list; the UI posts them as a JSON array string."""
        if not value:
            return []
        if isinstance(value, str):
            value = json.loads(value)
        return [str(tile_id) for tile_id in value]

    def recalculate_dict(self, request: HttpRequest):
        base_resource: str | None = request.POST.get("resourceBase", None)
        merge_resources: list[str] = request.POST.get("mergeResources", "").split(",")
        tiles_excluded = request.POST.get("excluded_tile_ids", "")

        resource = Resource.objects.get(pk=base_resource)
        graph = Graph.objects.get(graphid=resource.graph_id)

        source_references_id = self._source_reference_nodeid(graph.graphid)

        if not base_resource:
            raise MissingRequiredInputError(
                _("The 'resourceBase' parameter is required.")
            )

        base_resource_tiles = self._share_graph(Tile.objects.filter(resourceinstance=base_resource))

        if not base_resource_tiles:
            return {
                "success": True,
                "data": {
                    "info": "No",
                    "info_message": f"The resource with ID {base_resource} does not exist",
                },
            }
        excluded = self._excluded_tile_ids(tiles_excluded)
        # Validate first, as the preview does: it records the base values that
        # single-value conflicts may keep.
        try:
            self._validate_single_cards(base_resource_tiles, merge_resources, excluded)
        except ValueError as exc:
            return {"success": True, "data": {"info": "No", "info_message": str(exc)}}
        _, _, _, _, dict_counts, _, _ = self.calculate_which_added_which_removed(
            base_resource, merge_resources, source_references_id, excluded
        )
        kept_base_values, internal_links = self._preview_drops(base_resource, merge_resources, excluded)

        return {
            "success": True,
            "data": {
                "info": "Yes",
                "dict_counts": dict_counts,
                # Exclusions change what is dropped, so the warning is refreshed too.
                "kept_base_values": kept_base_values,
                "internal_links_dropped": internal_links,
            },
        }

    def get_name_card(self, tile: Tile):
        nodegroupid = str(tile.nodegroup_id)
        return self.get_card_name_by_nodegroupid(nodegroupid), nodegroupid

    def get_card_name_by_nodegroupid(self, nodegroupid):
        if not hasattr(self, "_summary_card_name_cache"):
            self._summary_card_name_cache = {}
        key = str(nodegroupid)
        if key in self._summary_card_name_cache:
            return self._summary_card_name_cache[key]

        nodegroupp = models.NodeGroup.objects.get(pk=nodegroupid)
        nodes = Node.objects.filter(nodegroup=nodegroupp)
        card_name = None
        for node in nodes:
            card_x_node_widgets = CardXNodeXWidget.objects.filter(node=node)
            if not card_x_node_widgets.exists():
                continue

            for widget in card_x_node_widgets:
                card: CardModel = widget.card
                if card:
                    card_name = str(card.name)
                    break
            if card_name:
                break
        self._summary_card_name_cache[key] = card_name or key
        return self._summary_card_name_cache[key]

    def calculate_which_added_which_removed(
        self,
        base_resource: str,
        merge_resources: list[str],
        source_references_id=str,
        excluded_tile_ids=None,
    ):

        self._uri_tile_replacements = {}
        base_resource_tiles = self._share_graph(Tile.objects.filter(resourceinstance=base_resource))
        dict_counts = {}
        if excluded_tile_ids is None:
            excluded_tile_ids = []
        unique_reference_resources = set()
        for tile in base_resource_tiles:
            card_name, node_group_id = self.get_name_card(tile)
            if card_name not in dict_counts:
                dict_counts[card_name] = {}
                if node_group_id == source_references_id:
                    for tile_data in _resource_references(
                        self._get_tile_data(tile).get(source_references_id)
                    ):
                        unique_reference_resources.add(tile_data.get("resourceId"))
                else:
                    dict_counts[card_name][str(base_resource) + "_pre"] = 1
            else:
                if node_group_id == source_references_id:
                    for tile_data in _resource_references(
                        self._get_tile_data(tile).get(source_references_id)
                    ):
                        unique_reference_resources.add(tile_data.get("resourceId"))
                else:
                    dict_counts[card_name][str(base_resource) + "_pre"] += 1
        if source_references_id:
            reference_card_name = self.get_card_name_by_nodegroupid(source_references_id)
            if len(unique_reference_resources) > 0:
                dict_counts[reference_card_name][str(base_resource) + "_pre"] = len(
                    unique_reference_resources
                )
        added_tile = {}
        removed_tile = {}
        added_tiles = []
        merged_tiles = []
        added_reference_tileid = []
        merged_reference_tileid = []

        for merge_resource in merge_resources:
            merge_resource_tiles = self._share_graph(
                Tile.objects.filter(resourceinstance=merge_resource)
            )

            added, removed, resource_id_added_, resource_id_merged_ = (
                self._process_merge_resource_preview(
                    merge_resource,
                    base_resource,
                    base_resource_tiles,
                    source_references_id,
                    excluded_tile_ids,
                )
            )
            merged_merge_resource_tiles_ids = [
                str(tile.tileid)
                for tile in merge_resource_tiles
                if str(tile.tileid) not in added
                and str(tile.tileid) not in excluded_tile_ids
            ]
            added_merge_resource_tiles_ids = [
                str(tile.tileid)
                for tile in merge_resource_tiles
                if str(tile.tileid) in added
            ]
            resource_id_added_ = list(set(resource_id_added_))

            resource_id_merged_ = list(set(resource_id_merged_))
            resource_id_added_ = [
                res for res in resource_id_added_ if res not in resource_id_merged_
            ]
            added_reference_tileid.extend(resource_id_added_)
            merged_reference_tileid.extend(resource_id_merged_)

            # clean the added and merged tiles for merge  for the cases of source referecnces
            for tile in merge_resource_tiles:
                if (
                    str(tile.tileid) in added
                    and str(tile.tileid) not in excluded_tile_ids
                ):
                    references = _resource_references(
                        self._get_tile_data(tile).get(source_references_id)
                    )
                    if references:
                        count_added = 0
                        for tile_data in references:
                            if tile_data.get("resourceId") in added_reference_tileid:
                                count_added += 1
                        if count_added == 0:
                            added_merge_resource_tiles_ids.remove(str(tile.tileid))
                            merged_merge_resource_tiles_ids.append(str(tile.tileid))

            added_tile[merge_resource] = {
                "added": added_merge_resource_tiles_ids,
                "merged": merged_merge_resource_tiles_ids,
            }
            added_tiles.extend(added_merge_resource_tiles_ids)
            merged_tiles.extend(merged_merge_resource_tiles_ids)

            for tile in merge_resource_tiles:
                card_name, node_group_id = self.get_name_card(tile)
                if card_name not in dict_counts:
                    dict_counts[card_name] = {}
                    if str(tile.tileid) in added:
                        if node_group_id == source_references_id:
                            dict_counts[card_name][str(merge_resource) + "_added"] = (
                                len(set(resource_id_added_))
                            )
                            dict_counts[card_name][str(merge_resource) + "_merged"] = (
                                len(set(resource_id_merged_))
                            )
                        else:
                            dict_counts[card_name][str(merge_resource) + "_added"] = 1
                    if str(tile.tileid) in merged_merge_resource_tiles_ids:
                        if node_group_id == source_references_id:
                            dict_counts[card_name][str(merge_resource) + "_merged"] = (
                                len(set(resource_id_merged_))
                            )
                        else:
                            dict_counts[card_name][str(merge_resource) + "_merged"] = 1
                    if str(tile.tileid) in excluded_tile_ids:
                        if node_group_id == source_references_id:
                            num, _ = self._count_source_references_tile(
                                str(tile.tileid)
                            )
                            dict_counts[card_name][str(merge_resource) + "_excluded"] = (
                                num
                            )
                        else:
                            dict_counts[card_name][str(merge_resource) + "_excluded"] = 1

                elif (
                    (card_name in dict_counts)
                    and (
                        str(merge_resource) + "_added"
                        not in dict_counts[card_name].keys()
                    )
                    and (str(tile.tileid) in added)
                ):
                    if node_group_id == source_references_id:
                        dict_counts[card_name][str(merge_resource) + "_added"] = len(
                            set(resource_id_added_)
                        )
                        dict_counts[card_name][str(merge_resource) + "_merged"] = len(
                            set(resource_id_merged_)
                        )
                    else:
                        dict_counts[card_name][str(merge_resource) + "_added"] = 1
                elif (
                    card_name in dict_counts
                    and str(merge_resource) + "_merged"
                    not in dict_counts[card_name].keys()
                ) and (str(tile.tileid) in merged_merge_resource_tiles_ids):
                    if node_group_id == source_references_id:
                        dict_counts[card_name][str(merge_resource) + "_merged"] = len(
                            set(resource_id_merged_)
                        )
                    else:
                        dict_counts[card_name][str(merge_resource) + "_merged"] = 1
                elif (
                    card_name in dict_counts
                    and str(merge_resource) + "_excluded"
                    not in dict_counts[card_name].keys()
                ) and (str(tile.tileid) in excluded_tile_ids):
                    if node_group_id == source_references_id:
                        num, _ = self._count_source_references_tile(str(tile.tileid))
                        dict_counts[card_name][str(merge_resource) + "_excluded"] = num
                    else:
                        dict_counts[card_name][str(merge_resource) + "_excluded"] = 1
                else:
                    if str(tile.tileid) in added:
                        if node_group_id == source_references_id:
                            dict_counts[card_name][str(merge_resource) + "_added"] = (
                                len(set(resource_id_added_))
                            )
                            dict_counts[card_name][str(merge_resource) + "_merged"] = (
                                len(set(resource_id_merged_))
                            )
                        else:
                            dict_counts[card_name][str(merge_resource) + "_added"] += 1
                    if str(tile.tileid) in merged_merge_resource_tiles_ids:
                        if node_group_id == source_references_id:
                            dict_counts[card_name][str(merge_resource) + "_merged"] = (
                                len(set(resource_id_merged_))
                            )
                        else:
                            dict_counts[card_name][str(merge_resource) + "_merged"] += 1
                    if str(tile.tileid) in excluded_tile_ids:
                        if node_group_id == source_references_id:
                            num, _ = self._count_source_references_tile(
                                str(tile.tileid)
                            )
                            dict_counts[card_name][
                                str(merge_resource) + "_excluded"
                            ] += num
                        else:
                            dict_counts[card_name][
                                str(merge_resource) + "_excluded"
                            ] += 1

        expected_keys = [f"{base_resource}_pre"]
        for mr in merge_resources:
            expected_keys.append(f"{mr}_added")
            expected_keys.append(f"{mr}_merged")
        expected_keys.append(f"{base_resource}_post_merge")

        # Ensure every card has all expected keys (fill missing with 0)
        for card_name in dict_counts:
            for k in expected_keys:
                dict_counts[card_name].setdefault(k, 0)

        for card_name, counts in dict_counts.items():
            pre_count = counts.get(str(base_resource) + "_pre", 0)
            added_count = sum(
                count for key, count in counts.items() if key.endswith("_added")
            )
            dict_counts[card_name][f"{base_resource}_post_merge"] = (
                added_count + pre_count
            )

        return (
            added_tile,
            removed_tile,
            added_tiles,
            merged_tiles,
            dict_counts,
            added_reference_tileid,
            merged_reference_tileid,
        )

    def get_node(self, nodeid):
        nodeid = str(nodeid)
        try:
            return self.node_lookup[nodeid]
        except KeyError:
            self.node_lookup[nodeid] = models.Node.objects.get(pk=nodeid)
            return self.node_lookup[nodeid]

    def _normalize_tile_match_value(self, value: Any) -> tuple[str, Any]:
        if isinstance(value, list):
            resource_ids: list[str] = []
            other_items: list[str] = []
            for item in value:
                if isinstance(item, dict) and "resourceId" in item:
                    resource_ids.append(str(item["resourceId"]))
                else:
                    other_items.append(
                        json.dumps(item, sort_keys=True, ensure_ascii=False)
                    )
            return (
                "list",
                (
                    tuple(sorted(resource_ids)),
                    tuple(sorted(other_items)),
                ),
            )

        if isinstance(value, dict):
            return ("dict", json.dumps(value, sort_keys=True, ensure_ascii=False))

        return ("scalar", value)

    def _tile_matches_on_keys(
        self, left_tile: Tile, right_tile: Tile, keys: list[str] | None
    ) -> bool:
        if not keys:
            return self._get_tile_data(left_tile) == self._get_tile_data(right_tile)

        left_info = self._get_tile_data(left_tile)
        right_info = self._get_tile_data(right_tile)
        for key in keys:
            if self._normalize_tile_match_value(
                left_info.get(key)
            ) != self._normalize_tile_match_value(right_info.get(key)):
                return False

        return True

    def _find_matching_tile(
        self, tile: Tile, candidates: list[Tile], keys: list[str] | None
    ) -> Tile | None:
        if not candidates:
            return None

        if len(candidates) == 1:
            return candidates[0]

        matches = [
            candidate
            for candidate in candidates
            if self._tile_matches_on_keys(tile, candidate, keys)
        ]
        if len(matches) == 1:
            return matches[0]

        return None

    def update_value(
        self,
        base: str,
        value: Tile,
        order: int,
        keys: list[str] | None,
        parenttile: Tile | None = None,
    ):
        value.resourceinstance = Resource.objects.get(pk=base)
        value.sortorder = order
        if parenttile is not None:
            value.parenttile = parenttile
        self._tile_save(value)

        if not keys:
            return
        nameInfo = self._get_tile_data(value)
        for key in keys:
            if nameInfo[key] is None:
                continue
            for info in _resource_references(nameInfo[key]):
                for rxr in ResourceXResource.objects.filter(
                    resourcexid=info["resourceXresourceId"]
                ):
                    setattr(rxr, RXR_FROM_FIELD, Resource.objects.get(pk=base))
                    self._resource_x_resource_save(rxr)

    def merge_reference(
        self, baseId: str, valueMerge: Tile, base: Tile, keys: list[str] | None
    ):
        self._merge_reference_values(baseId, valueMerge, base, keys)

    def merge_reference_preview(
        self,
        baseId: str,
        valueMerge: Tile,
        base: Tile,
        source_references_id: str,
        keys: list[str] | None,
    ):
        return self._merge_reference_values(
            baseId, valueMerge, base, keys, source_references_id, preview=True
        )

    def _merge_reference_values(
        self,
        baseId: str,
        valueMerge: Tile,
        base: Tile,
        keys: list[str] | None,
        source_references_id: str | None = None,
        *,
        preview: bool = False,
    ):
        added_tile = []
        removed_tile = []
        resource_id_added = []
        resource_id_merged = []
        valueInfo = self._get_tile_data(valueMerge)
        baseInfo = dict(self._get_tile_data(base))
        list_keys = []
        # Validate scalar metadata before changing tiles or relationship rows.
        for key in keys or []:
            node = self.get_node(key)
            # Single resource-instance values are also lists of references.
            if node.datatype == "resource-instance" or self._collects_multiple_values(node):
                list_keys.append(key)
            else:
                baseInfo[key] = self._single_card_value(baseInfo.get(key), valueInfo.get(key))
        for key in list_keys:
            references = list(_resource_references(baseInfo.get(key)))
            for reference in _resource_references(valueInfo.get(key)):
                metadata = {k: v for k, v in reference.items() if k != "resourceXresourceId"}
                for retained in references:
                    if retained["resourceId"] == reference["resourceId"] and metadata != {
                        k: v for k, v in retained.items() if k != "resourceXresourceId"
                    }:
                        raise ValueError(
                            f"Cannot merge: conflicting relationship metadata for resource "
                            f"{reference['resourceId']} in node {key}; "
                            f"base tile {base.tileid}; source tile {valueMerge.tileid}"
                        )
                references.append(reference)
        for key in list_keys:
            base_values = _list_values(baseInfo.get(key))
            for info in _list_values(valueInfo.get(key)):
                is_resource = isinstance(info, dict) and "resourceId" in info
                retained = next(
                    (
                        item
                        for item in base_values
                        if isinstance(item, dict)
                        and is_resource
                        and item.get("resourceId") == info["resourceId"]
                    ),
                    None,
                )
                if retained is not None:
                    if key == source_references_id:
                        resource_id_merged.append(info["resourceId"])
                    if (
                        not preview
                        and info["resourceXresourceId"] != retained["resourceXresourceId"]
                    ):
                        for rxr in ResourceXResource.objects.filter(
                            resourcexid=info["resourceXresourceId"]
                        ):
                            self._resource_x_resource_delete(rxr)
                    continue
                if not is_resource and info in base_values:
                    continue
                if is_resource and not preview:
                    for rxr in ResourceXResource.objects.filter(
                        resourcexid=info["resourceXresourceId"]
                    ):
                        setattr(rxr, RXR_FROM_FIELD, Resource.objects.get(pk=baseId))
                        setattr(rxr, RXR_TILE_FIELD, base)
                        self._resource_x_resource_save(rxr)
                base_values.append(info)
                baseInfo[key] = base_values
                added_tile.append(str(valueMerge.tileid))
                if is_resource and key == source_references_id:
                    resource_id_added.append(info["resourceId"])

        base.data = baseInfo
        if keys and not preview:
            self._tile_save(base)

        return added_tile, removed_tile, resource_id_added, resource_id_merged

    def _repeat_metadata_matches(self, left: Tile, right: Tile) -> bool:
        left_data, right_data = self._get_tile_data(left), self._get_tile_data(right)
        for key in left_data.keys() | right_data.keys():
            left_value, right_value = left_data.get(key), right_data.get(key)
            if isinstance(left_value, list) and isinstance(right_value, list):
                continue
            # Scalar metadata distinguishes repeat occurrences, even at the same location.
            if left_value != right_value:
                return False
        return True

    def check_information_preview(
        self,
        matching_row: list[Tile],
        value: Tile,
        keys: list[str],
        base: str,
        flagParent: bool,
        source_references_id: str,
        childtileid: str | None = None,
        matching_child: list[Tile] | None = None,
        childKeys: list[str] | None = None,
    ):
        added_tile = []
        removed_tile = []
        resource_id_added = []
        resource_id_merged = []
        matching_row = [tile for tile in matching_row if self._repeat_metadata_matches(tile, value)]
        parent_tile_exists = Tile.objects.filter(tileid=value.tileid).exists()
        key_of_string_value = self.check_if_values_contain_string_value([value], keys)

        if parent_tile_exists and not flagParent and not key_of_string_value:
            if not matching_row:
                for tile in Tile.objects.filter(tileid=value.tileid):
                    added_tile.append(str(tile.tileid))
            else:
                order = max((row.sortorder or 0) for row in matching_row) + 1
                added, removed, added_reference_id, merged_reference_id = (
                    self.check_for_same_information_preview(
                        value=value,
                        matching_tiles=matching_row,
                        keys=keys,
                        flag_label=key_of_string_value is None,
                        order=order,
                        baseId=base,
                        source_references_id=source_references_id,
                    )
                )
                added_tile.extend(added)
                removed_tile.extend(removed)
                resource_id_added.extend(added_reference_id)
                resource_id_merged.extend(merged_reference_id)
        else:
            info = self._get_tile_data(value)

            if flagParent:
                if matching_row == [] and childtileid:
                    added_tile.append(str(childtileid))
                else:
                    if not key_of_string_value:
                        added_tile.append(str(childtileid))
                    else:
                        for tile in matching_row:
                            infoName = self._get_tile_data(tile)
                            if infoName[key_of_string_value] is None:
                                continue
                            if (
                                info[key_of_string_value]["en"]
                                == infoName[key_of_string_value]["en"]
                            ):
                                baseInfo = Tile.objects.get(pk=childtileid)
                                if self._get_uri_node_ids(baseInfo):
                                    added_tile.append(str(childtileid))
                                    return (
                                        added_tile, removed_tile,
                                        resource_id_added, resource_id_merged,
                                    )
                                if matching_child:
                                    for child in matching_child:
                                        if (
                                            child.parenttile
                                            and child.parenttile.tileid == tile.tileid
                                        ):
                                            if not self._repeat_metadata_matches(child, baseInfo):
                                                continue
                                            if (
                                                childKeys
                                                and self._has_distinct_single_reference(
                                                    child, baseInfo, childKeys
                                                )
                                            ):
                                                continue
                                            (
                                                added,
                                                removed,
                                                resource_id_added,
                                                resource_id_merged,
                                            ) = self.merge_reference_preview(
                                                base,
                                                baseInfo,
                                                child,
                                                source_references_id,
                                                childKeys,
                                            )
                                            added_tile.extend(added)
                                            removed_tile.extend(removed)
                                            return (
                                                added_tile,
                                                removed_tile,
                                                resource_id_added,
                                                resource_id_merged,
                                            )
                        added_tile.append(str(childtileid))

            else:
                if matching_row == []:
                    added_tile.append(str(value.tileid))
                else:
                    if not key_of_string_value:
                        order = max(row.sortorder or 0 for row in matching_row) + 1
                        key_of_string_value = self.check_if_values_contain_string_value(
                            matching_row, keys
                        )
                        if key_of_string_value:
                            added_tile.append(str(value.tileid))
                        else:
                            (
                                added,
                                removed,
                                added_reference_id,
                                merged_reference_id,
                            ) = self.check_for_same_information_preview(
                                value=value,
                                matching_tiles=matching_row,
                                keys=keys,
                                flag_label=key_of_string_value is None,
                                order=order,
                                baseId=base,
                                source_references_id=source_references_id,
                            )
                            added_tile.extend(added)
                            removed_tile.extend(removed)
                            resource_id_added.extend(added_reference_id)
                            resource_id_merged.extend(merged_reference_id)
                    else:
                        for name in matching_row:
                            nameInfo = self._get_tile_data(name)
                            if nameInfo.get(key_of_string_value) is None:
                                continue
                            if (
                                info[key_of_string_value]["en"]
                                == nameInfo[key_of_string_value]["en"]
                            ):
                                if self._has_distinct_single_reference(
                                    name, value, keys
                                ):
                                    continue
                                (
                                    added,
                                    removded,
                                    resource_id_added,
                                    resource_id_merged,
                                ) = self.merge_reference_preview(
                                    base, value, name, source_references_id, keys
                                )
                                added_tile.extend(added)
                                removed_tile.extend(removded)
                                return (
                                    added_tile,
                                    removed_tile,
                                    resource_id_added,
                                    resource_id_merged,
                                )
                        added_tile.append(str(value.tileid))
        return added_tile, removed_tile, resource_id_added, resource_id_merged

    def check_information(
        self,
        matching_row: list[Tile],
        value: Tile,
        keys: list[str],
        base: str,
        flagParent: bool,
        childtileid: str | None = None,
        matching_child: list[Tile] | None = None,
        childKeys: list[str] | None = None,
    ):
        matching_row = [tile for tile in matching_row if self._repeat_metadata_matches(tile, value)]
        parent_tile_exists = Tile.objects.filter(tileid=value.tileid).exists()
        key_of_string_value = self.check_if_values_contain_string_value([value], keys)

        if parent_tile_exists and not flagParent and not key_of_string_value:
            if not matching_row:
                for rxr in ResourceXResource.objects.filter(
                    **{RXR_TILE_FIELD: value.tileid}
                ):
                    setattr(
                        rxr,
                        RXR_FROM_FIELD,
                        Resource.objects.get(pk=base),
                    )
                    self._resource_x_resource_save(rxr)
                for tile in Tile.objects.filter(tileid=value.tileid):
                    tile.resourceinstance = Resource.objects.get(pk=base)
                    self._tile_save(tile)
            else:
                order = max((row.sortorder or 0) for row in matching_row) + 1
                _ = self.check_for_same_information(
                    value,
                    matching_row,
                    keys,
                    flag_label=key_of_string_value is None,
                    order=order,
                    baseId=base,
                )
        else:
            info = self._get_tile_data(value)

            if flagParent:
                if matching_row == [] and childtileid:
                    baseInfo = Tile.objects.get(tileid=childtileid)
                    self.update_value(base, baseInfo, 0, childKeys)
                else:
                    matched_parent_tile = self._find_matching_tile(
                        value, matching_row, keys
                    )
                    if not key_of_string_value:
                        order = 0
                        if matching_child:
                            order = (
                                max(row.sortorder or 0 for row in matching_child) + 1
                            )
                        baseInfo = Tile.objects.get(pk=childtileid)
                        self.update_value(
                            base,
                            baseInfo,
                            order,
                            childKeys,
                            parenttile=matched_parent_tile,
                        )
                    else:
                        for tile in matching_row:
                            infoName = self._get_tile_data(tile)
                            if infoName[key_of_string_value] is None:
                                continue
                            if (
                                info[key_of_string_value]["en"]
                                == infoName[key_of_string_value]["en"]
                            ):
                                baseInfo = Tile.objects.get(pk=childtileid)
                                if self._get_uri_node_ids(baseInfo):
                                    order = max(
                                        (child.sortorder or 0 for child in matching_child or []),
                                        default=-1,
                                    ) + 1
                                    self.update_value(
                                        base, baseInfo, order, childKeys, parenttile=tile
                                    )
                                    return None
                                if matching_child:
                                    for child in matching_child:
                                        if (
                                            child.parenttile
                                            and child.parenttile.tileid == tile.tileid
                                        ):
                                            if not self._repeat_metadata_matches(child, baseInfo):
                                                continue
                                            if (
                                                childKeys
                                                and self._has_distinct_single_reference(
                                                    child, baseInfo, childKeys
                                                )
                                            ):
                                                continue
                                            self.merge_reference(
                                                base, baseInfo, child, childKeys
                                            )
                                            return None
                                order = baseInfo.sortorder or 0
                                # Reparent the moved child to the matched base
                                # parent so it survives cleanup of the merge
                                # resource tiles.
                                self.update_value(
                                    base,
                                    baseInfo,
                                    order,
                                    childKeys,
                                    parenttile=tile,
                                )
                                return None
                        baseInfo = Tile.objects.get(pk=childtileid)
                        order = baseInfo.sortorder or 0
                        self.update_value(base, baseInfo, order, childKeys)

            else:
                if matching_row == []:
                    self.update_value(base, value, 0, keys)
                else:
                    if not key_of_string_value:
                        order = max(row.sortorder or 0 for row in matching_row) + 1
                        key_of_string_value = self.check_if_values_contain_string_value(
                            matching_row, keys
                        )
                        if key_of_string_value:
                            self.update_value(base, value, order, keys)
                        else:
                            _ = self.check_for_same_information(
                                value,
                                matching_row,
                                keys,
                                flag_label=key_of_string_value is None,
                                order=order,
                                baseId=base,
                            )
                    else:
                        for name in matching_row:
                            nameInfo = self._get_tile_data(name)
                            if nameInfo.get(key_of_string_value) is None:
                                continue
                            if (
                                info[key_of_string_value]["en"]
                                == nameInfo[key_of_string_value]["en"]
                            ):
                                if self._has_distinct_single_reference(
                                    name, value, keys
                                ):
                                    continue
                                self.merge_reference(base, value, name, keys)
                                return None
                        order = max((row.sortorder or 0) for row in matching_row) + 1
                        self.update_value(base, value, order, keys)

    def write(self, request: HttpRequest):
        base_resource = request.POST.get("resourceBase", None)
        merge_resources = request.POST.get("mergeResources", "").split(",")

        load_details = {
            "baseResource": base_resource,
            "mergeResources": merge_resources,
        }

        with connection.cursor() as cursor:
            event_created = self.create_load_event(cursor, load_details)
            if event_created["success"]:
                response = self.run_bulk_task_async(request, self.loadid)
            else:
                self.log_event(cursor, "failed")
                return {"success": False, "data": event_created["message"]}
        return response

    def _get_uri_node_ids(self, tile: Tile) -> list[str]:
        return [
            key
            for key, value in self._get_tile_data(tile).items()
            if (
                value is None
                or isinstance(value, dict) and (not value or "url" in value)
            )
            and self.get_node(key).datatype == "url"
        ]

    def _uri_tiles_share_context(self, source: Tile, retained: Tile) -> bool:
        source_parent, retained_parent = source.parenttile, retained.parenttile
        while source_parent or retained_parent:
            if not source_parent or not retained_parent:
                return False
            source_parent = self._uri_tile_replacements.get(
                str(source_parent.tileid), source_parent
            )
            if source_parent.tileid == retained_parent.tileid:
                return True
            if (
                source_parent.nodegroup != retained_parent.nodegroup
                or source_parent.provisionaledits
                or retained_parent.provisionaledits
                or self._get_tile_data(source_parent)
                != self._get_tile_data(retained_parent)
            ):
                return False
            source_parent, retained_parent = (
                source_parent.parenttile, retained_parent.parenttile
            )
        return True

    def _merge_duplicate_uri_tile(
        self, tile: Tile, base_tiles: list[Tile], *, preview: bool = False
    ) -> bool:
        uri_keys = self._get_uri_node_ids(tile)
        source_data = self._get_tile_data(tile)
        if (
            not uri_keys
            or tile.provisionaledits
            or not any(
                isinstance(source_data[key], dict) and source_data[key].get("url")
                for key in uri_keys
            )
        ):
            return False
        for retained in base_tiles:
            if (
                retained.nodegroup != tile.nodegroup
                or retained.provisionaledits
                or not self._uri_tiles_share_context(tile, retained)
            ):
                continue
            retained_data = self._get_tile_data(retained)
            merged_data = dict(retained_data)
            for key in source_data.keys() | retained_data.keys():
                source_value, retained_value = (
                    source_data.get(key), retained_data.get(key)
                )
                if key not in uri_keys:
                    if source_value != retained_value:
                        break
                    continue
                if not isinstance(source_value, dict):
                    if source_value != retained_value:
                        break
                    continue
                if not isinstance(retained_value, dict):
                    break
                if any(
                    source_value.get(name) != retained_value.get(name)
                    for name in source_value.keys() | retained_value.keys()
                    if name != "url_label"
                ):
                    break
                source_label, retained_label = (
                    source_value.get("url_label"), retained_value.get("url_label")
                )
                if source_label and retained_label and source_label != retained_label:
                    break
                if source_label and not retained_label:
                    merged_data[key] = {**retained_value, "url_label": source_label}
            else:
                if ResourceXResource.objects.filter(
                    **{RXR_TILE_FIELD: tile.tileid}
                ).exists():
                    return False
                if merged_data != retained_data:
                    retained.data = merged_data
                    if not preview:
                        self._tile_save(retained)
                # Keep the source intact for descendant processing and logged cleanup/undo.
                self._uri_tile_replacements[str(tile.tileid)] = retained
                return True
        return False

    def _collects_multiple_values(self, node) -> bool:
        return self.datatype_factory.get_instance(node.datatype).collects_multiple_values()

    @staticmethod
    def _single_card_value(base, source, keep_base=False, original=None):
        """Merge one node value of a single-value card.

        With keep_base, a conflict keeps the current value only where the matching
        leaf of the original base value (before any merge resource) was nonblank,
        for example one language of a multilingual string. A conflict between two
        merge resources over a leaf the base left blank is refused in any order.
        """
        if base == source or source in (None, "", [], {}):
            return base
        if base in (None, "", [], {}):
            return source
        if isinstance(base, list) and isinstance(source, list):
            merged = list(base)
            for item in source:
                duplicate = next((old for old in merged if isinstance(old, dict)
                    and isinstance(item, dict) and old.get("resourceId")
                    and old.get("resourceId") == item.get("resourceId")), None)
                if duplicate is not None:
                    merged[merged.index(duplicate)] = Resourcesmerge._single_card_value(duplicate, item)
                elif item not in merged:
                    merged.append(item)
            return merged
        if isinstance(base, dict) and isinstance(source, dict):
            merged = dict(base)
            for key, value in source.items():
                if key == "resourceXresourceId" and base.get("resourceId") == source.get("resourceId"):
                    continue
                merged[key] = Resourcesmerge._single_card_value(
                    base.get(key), value, keep_base,
                    original.get(key) if isinstance(original, dict) else None,
                )
            return merged
        if keep_base and original not in (None, "", [], {}):
            return base
        raise ValueError("Conflicting nonblank values in a single-occurrence card")

    def _single_card_data(self, retained, source):
        if retained.provisionaledits or source.provisionaledits:
            raise ValueError("Review provisional edits before merging single-occurrence cards")
        base_data, source_data = self._get_tile_data(retained), self._get_tile_data(source)
        merged = dict(base_data)
        for key, value in source_data.items():
            base_value = base_data.get(key)
            node = self.get_node(key)
            if self._collects_multiple_values(node):
                base_value, value = _list_values(base_value), _list_values(value)
            try:
                merged[key] = self._single_card_value(base_value, value)
            except ValueError as exc:
                # Keep the base value only where the base originally had one; references,
                # multi-value nodes and conflicts between sources over a blank base still refuse.
                original = getattr(self, "_original_base_data", {}).get(str(retained.tileid), {}).get(key)
                if (original in (None, "", [], {}) or node.datatype == "resource-instance"
                        or self._collects_multiple_values(node)):
                    raise ValueError(
                        f"{exc}: node {key}; base tile {retained.tileid}; source tile {source.tileid}"
                    ) from exc
                try:
                    merged[key] = self._single_card_value(
                        base_value, value, keep_base=True, original=original
                    )
                except ValueError as leaf_exc:
                    raise ValueError(
                        f"{leaf_exc}: node {key}; base tile {retained.tileid}; source tile {source.tileid}"
                    ) from leaf_exc
                self._kept_base_values.append({
                    "nodeId": key,
                    "node": getattr(node, "name", key),
                    "baseTile": str(retained.tileid),
                    "sourceTile": str(source.tileid),
                    "sourceResource": str(getattr(source, "resourceinstance_id", None)
                                          or getattr(source, "resourceinstance", "")),
                    "keptValue": original,
                    "droppedValue": value,
                })
        return merged

    def _validate_single_cards(self, base_tiles, sources, excluded=()):
        from copy import copy, deepcopy

        # Original base values decide where single-value conflicts may keep the base.
        self._original_base_data = {
            str(tile.tileid): deepcopy(self._get_tile_data(tile)) for tile in base_tiles
        }
        self._kept_base_values = []
        # Simulate parent mappings and combined data before any source is written.
        contexts = {}
        # Candidates of each context by data, so finding equal tiles is a lookup, not a scan.
        by_data = {}
        parents = {}
        excluded = set(map(str, excluded))
        for tile in self._order_tiles_parent_first(list(base_tiles)):
            parent_id = str(tile.parenttile_id) if tile.parenttile_id else None
            key = (str(tile.nodegroup.nodegroupid), parent_id)
            retained = copy(tile)
            contexts.setdefault(key, []).append(retained)
            by_data.setdefault(key, {}).setdefault(
                _frozen(self._get_tile_data(retained)), []
            ).append(retained)
            parents[str(tile.tileid)] = retained
        for owner in sources:
            # Plain rows: the check reads model fields only, and a Tile parses its own
            # copy of the published graph (about 1.6 MB) that this loop would keep.
            tiles = self._order_tiles_parent_first(
                list(
                    models.TileModel.objects.filter(
                        resourceinstance=owner
                    ).select_related("nodegroup")
                )
            )
            # Point each tile at its loaded parent, so walking ancestors runs no query per
            # tile. A parent outside this list is still read from the database.
            loaded = {str(tile.tileid): tile for tile in tiles}
            for tile in tiles:
                if str(tile.parenttile_id) in loaded:
                    tile.parenttile = loaded[str(tile.parenttile_id)]
            singleton_ancestors = set()
            for tile in tiles:
                if str(tile.tileid) in excluded or str(tile.nodegroup.cardinality) != "1":
                    continue
                parent = tile.parenttile
                while parent:
                    singleton_ancestors.add(str(parent.tileid))
                    parent = parent.parenttile
            for tile in tiles:
                if str(tile.tileid) in excluded:
                    continue
                ancestor = tile.parenttile
                while ancestor:
                    if str(ancestor.tileid) in excluded:
                        raise ValueError(
                            "A selected tile has an excluded parent; exclude its descendants too"
                        )
                    ancestor = ancestor.parenttile
                parent = (
                    parents.get(str(tile.parenttile.tileid), tile.parenttile)
                    if tile.parenttile
                    else None
                )
                key = (
                    str(tile.nodegroup.nodegroupid),
                    str(parent.tileid) if parent else None,
                )
                candidates = contexts.setdefault(key, [])
                if str(tile.nodegroup.cardinality) == "1":
                    if len(candidates) > 1:
                        raise ValueError(
                            "Ambiguous parent context for a single-occurrence card"
                        )
                    if candidates:
                        retained = copy(candidates[0])
                        retained.data = self._single_card_data(retained, tile)
                        candidates[0] = retained
                    else:
                        retained = copy(tile)
                        retained.parenttile = parent
                        candidates.append(retained)
                else:
                    data_key = _frozen(self._get_tile_data(tile))
                    same_data = by_data.setdefault(key, {}).setdefault(data_key, [])
                    matches = [
                        old
                        for old in same_data
                        if not old.provisionaledits
                        and not tile.provisionaledits
                        and self._get_tile_data(old) == self._get_tile_data(tile)
                    ]
                    if str(tile.tileid) in singleton_ancestors:
                        source_data = self._get_tile_data(tile)
                        source_refs = {
                            r["resourceId"]
                            for v in source_data.values()
                            for r in _resource_references(v)
                        }
                        for old in candidates:
                            if old in matches:
                                continue
                            old_data = self._get_tile_data(old)
                            shared_label = any(
                                isinstance(value, dict)
                                and value.get("en")
                                and isinstance(old_data.get(key), dict)
                                and value["en"] == old_data[key].get("en")
                                for key, value in source_data.items()
                            )
                            old_refs = {
                                r["resourceId"]
                                for v in old_data.values()
                                for r in _resource_references(v)
                            }
                            no_label = not any(
                                isinstance(v, dict) and v.get("en")
                                for v in source_data.values()
                            )
                            if (
                                shared_label
                                or source_refs & old_refs
                                or (no_label and len(candidates) == 1)
                            ):
                                raise ValueError(
                                    "Ambiguous parent context for a single-occurrence card; review parent metadata"
                                )
                    if len(matches) > 1 and str(tile.tileid) in singleton_ancestors:
                        raise ValueError(
                            "Ambiguous parent context for a single-occurrence card"
                        )
                    if len(matches) == 1:
                        retained = matches[0]
                    else:
                        retained = copy(tile)
                        retained.parenttile = parent
                        candidates.append(retained)
                        same_data.append(retained)
                parents[str(tile.tileid)] = retained
        # The simulation's records are discarded; preview and write record their own.
        self._kept_base_values = []

    def _single_card_parent(self, tile, base_tiles, base_resource):
        if not tile.parenttile:
            return None
        parent = tile.parenttile
        mapped = self._uri_tile_replacements.get(str(parent.tileid))
        if mapped is not None:
            return mapped
        moved = list(Tile.objects.filter(tileid=parent.tileid, resourceinstance=base_resource))
        if moved:
            return moved[0]
        context = self._uri_tile_replacements.get(str(parent.parenttile.tileid), parent.parenttile) if parent.parenttile else None
        matches = [old for old in base_tiles if old.nodegroup == parent.nodegroup
                   and (old.parenttile.tileid if old.parenttile else None) == (context.tileid if context else None)
                   and self._get_tile_data(old) == self._get_tile_data(parent)]
        return matches[0] if len(matches) == 1 else None

    def _retain_single_card(self, retained, tile, base_resource, *, preview=False):
        merged = self._single_card_data(retained, tile)
        if not preview:
            accepted = {str(ref.get("resourceXresourceId"))
                        for value in merged.values() for ref in _resource_references(value)}
            for rxr in ResourceXResource.objects.filter(**{RXR_TILE_FIELD: tile.tileid}):
                if str(rxr.resourcexid) in accepted:
                    setattr(rxr, RXR_FROM_FIELD, Resource.objects.get(pk=base_resource))
                    setattr(rxr, RXR_TILE_FIELD, retained)
                    self._resource_x_resource_save(rxr)
        retained.data = merged
        if not preview:
            self._tile_save(retained)
        self._uri_tile_replacements[str(tile.tileid)] = retained

    def _process_merge_tile_preview(
        self,
        resource: str,
        tile: Tile,
        base_resource: str,
        base_tiles: list[Tile],
        source_references_id: str,
    ):
        if self._merge_duplicate_uri_tile(tile, base_tiles, preview=True):
            return [], [], [], []
        added_tile = []
        removed_tile = []
        resource_id_added = []
        resource_id_merged = []
        nodegroupid = str(tile.nodegroup.nodegroupid)

        if not self.nodegroups.get(nodegroupid):
            self.nodegroups[nodegroupid] = NodeGroup.objects.get(
                nodegroupid=nodegroupid
            )

        cardinality = str(self.nodegroups[nodegroupid].cardinality)
        parent_tile_id: str | None = (
            str(tile.parenttile.tileid) if tile.parenttile else None
        )
        # base_tiles einai auta pou erxountai apo to base resource kai sta matching_tiles_by_nodegroups kratame ta tiles pou exoun to sugkekrimeno nodegroupid opws auta
        # apo to tile tou merge resource pou koitame
        matching_tiles_by_nodegroups = [
            same for same in base_tiles if same.nodegroup == tile.nodegroup
        ]

        information = self._get_tile_data(tile)
        keys = list(
            information.keys()
        )  # einai ta node pou exei mesa to tile mesa se auto to nodegroupid ta keys dld sto tiledata
        logger.warning(f"Tile {tile.tileid} has keys {keys}")
        logger.warning(f"{base_resource}")

        retained_parent = self._single_card_parent(tile, base_tiles, base_resource) if cardinality == "1" else None
        if cardinality == "1" and retained_parent is not None:
            children = [same for same in matching_tiles_by_nodegroups
                        if same.parenttile and same.parenttile.tileid == retained_parent.tileid]
            if len(children) > 1:
                raise ValueError("Multiple base tiles in a single-occurrence card")
            if children:
                self._retain_single_card(children[0], tile, base_resource, preview=True)
                return [str(children[0].tileid)], [], [], []
            tile.parenttile = retained_parent
            self._uri_tile_replacements[str(tile.tileid)] = tile
            return [str(tile.tileid)], [], [], []

        if cardinality != "1" or parent_tile_id is not None:
            if parent_tile_id is None:
                added, removed, resource_id_added_, resource_id_merged_ = (
                    self.check_information_preview(
                        matching_row=matching_tiles_by_nodegroups,
                        value=tile,
                        keys=keys,
                        base=base_resource,
                        flagParent=False,
                        source_references_id=source_references_id,
                    )
                )
                added_tile.extend(added)
                removed_tile.extend(removed)
                resource_id_added.extend(resource_id_added_)
                resource_id_merged.extend(resource_id_merged_)

                return added_tile, removed_tile, resource_id_added, resource_id_merged

            parent_tiles = (
                [self._uri_tile_replacements[parent_tile_id]]
                if parent_tile_id in self._uri_tile_replacements
                else Tile.objects.filter(tileid=parent_tile_id)
            )

            for parent_tile in parent_tiles:
                matching_row = (
                    [parent_tile]
                    if parent_tile_id in self._uri_tile_replacements
                    else [same for same in base_tiles if same.nodegroup == parent_tile.nodegroup]
                )
                parent_keys: list[str] = list((self._get_tile_data(parent_tile)).keys())
                added, removed, resource_id_added_, resource_id_merged_ = (
                    self.check_information_preview(
                        matching_row=matching_row,
                        value=parent_tile,  # it comes from tile which comes from the merge resource
                        keys=parent_keys,
                        base=base_resource,
                        flagParent=True,
                        childtileid=str(
                            tile.tileid
                        ),  # it comes also from the merge resource
                        matching_child=matching_tiles_by_nodegroups,
                        childKeys=keys,
                        source_references_id=source_references_id,
                    )
                )
                added_tile.extend(added)
                removed_tile.extend(removed)
                resource_id_added.extend(resource_id_added_)
                resource_id_merged.extend(resource_id_merged_)

        else:
            tiles_with_matching_nodegroup = [
                same for same in base_tiles if same.nodegroup == tile.nodegroup
            ]
            if tiles_with_matching_nodegroup == []:
                added_tile.append(str(tile.tileid))
            else:
                if len(tiles_with_matching_nodegroup) != 1:
                    raise ValueError("Multiple base tiles in a single-occurrence card")
                retained = tiles_with_matching_nodegroup[0]
                self._retain_single_card(retained, tile, base_resource, preview=True)
                added_tile.append(str(retained.tileid))
        return added_tile, removed_tile, resource_id_added, resource_id_merged

    def _process_merge_tile(
        self,
        resource: str,
        tile: Tile,
        base_resource: str,
        base_tiles: list[Tile],
    ):
        if self._merge_duplicate_uri_tile(tile, base_tiles):
            return
        nodegroupid = str(tile.nodegroup.nodegroupid)

        if not self.nodegroups.get(nodegroupid):
            self.nodegroups[nodegroupid] = NodeGroup.objects.get(
                nodegroupid=nodegroupid
            )

        cardinality = str(self.nodegroups[nodegroupid].cardinality)

        parent_tile_id: str | None = (
            str(tile.parenttile.tileid) if tile.parenttile else None
        )
        # base_tiles einai auta pou erxountai apo to base resource kai sta matching_tiles_by_nodegroups kratame ta tiles pou exoun to sugkekrimeno nodegroupid opws auta
        # apo to tile tou merge resource pou koitame
        matching_tiles_by_nodegroups = [
            same for same in base_tiles if same.nodegroup == tile.nodegroup
        ]

        information = self._get_tile_data(tile)
        keys = list(
            information.keys()
        )  # einai ta node pou exei mesa to tile mesa se auto to nodegroupid ta keys dld sto tiledata

        retained_parent = self._single_card_parent(tile, base_tiles, base_resource) if cardinality == "1" else None
        if cardinality == "1" and retained_parent is not None:
            children = [same for same in matching_tiles_by_nodegroups
                        if same.parenttile and same.parenttile.tileid == retained_parent.tileid]
            if len(children) > 1:
                raise ValueError("Multiple base tiles in a single-occurrence card")
            if children:
                self._retain_single_card(children[0], tile, base_resource, preview=False)
                return
            self.update_value(base_resource, tile, tile.sortorder or 0, keys, parenttile=retained_parent)
            return

        if cardinality != "1" or parent_tile_id is not None:
            if parent_tile_id is None:
                self.check_information(
                    matching_tiles_by_nodegroups,
                    tile,
                    keys,
                    base_resource,
                    False,
                )
                return

            parent_tiles = (
                [self._uri_tile_replacements[parent_tile_id]]
                if parent_tile_id in self._uri_tile_replacements
                else Tile.objects.filter(tileid=parent_tile_id)
            )

            for parent_tile in parent_tiles:
                matching_row = (
                    [parent_tile]
                    if parent_tile_id in self._uri_tile_replacements
                    else [same for same in base_tiles if same.nodegroup == parent_tile.nodegroup]
                )
                parent_keys: list[str] = list((self._get_tile_data(parent_tile)).keys())
                self.check_information(
                    matching_row,
                    parent_tile,
                    parent_keys,
                    base_resource,
                    True,
                    childtileid=str(tile.tileid),
                    matching_child=matching_tiles_by_nodegroups,
                    childKeys=keys,
                )

        else:
            tiles_with_matching_nodegroup = [
                same for same in base_tiles if same.nodegroup == tile.nodegroup
            ]
            if tiles_with_matching_nodegroup == []:
                for rxr in ResourceXResource.objects.filter(
                    **{RXR_TILE_FIELD: tile.tileid}
                ):
                    setattr(
                        rxr,
                        RXR_FROM_FIELD,
                        Resource.objects.get(pk=base_resource),
                    )
                    self._resource_x_resource_save(rxr)

                tile.resourceinstance = Resource.objects.get(pk=base_resource)
                self._tile_save(tile)
            else:
                if len(tiles_with_matching_nodegroup) != 1:
                    raise ValueError("Multiple base tiles in a single-occurrence card")
                retained = tiles_with_matching_nodegroup[0]
                self._retain_single_card(retained, tile, base_resource)

    @staticmethod
    def _order_tiles_parent_first(tiles: list[Tile]) -> list[Tile]:
        tile_ids = {str(tile.tileid) for tile in tiles}
        children: dict[str, list[Tile]] = {}
        ordered = []
        for tile in tiles:
            parent_id = str(tile.parenttile_id) if tile.parenttile_id else None
            if parent_id in tile_ids:
                children.setdefault(parent_id, []).append(tile)
            else:
                ordered.append(tile)
        for tile in ordered:
            ordered.extend(children.get(str(tile.tileid), []))
        if len(ordered) != len(tiles):
            raise ValueError("Cannot merge tiles with cyclic parents")
        return ordered

    def _process_merge_resource_preview(
        self,
        resource: str,
        base_resource: str,
        base_tiles: list[Tile],
        source_references_id: str,
        excluded_tile_ids: list[str] | None = None,
    ):
        if excluded_tile_ids is None:
            excluded_tile_ids = []

        merge_resource_tiles = self._order_tiles_parent_first(
            sorted(
                self._share_graph(Tile.objects.filter(resourceinstance=resource)),
                key=lambda tile: tile.sortorder or 0,
            )
        )
        added_tile = []
        removed_tile = []
        resource_id_added = []
        resource_id_merged = []

        for merge_resource_tile in merge_resource_tiles:
            if str(merge_resource_tile.tileid) in excluded_tile_ids:
                continue
            added, removed, resource_id_added_, resource_id_merged_ = (
                self._process_merge_tile_preview(
                    resource,
                    merge_resource_tile,
                    base_resource,
                    base_tiles,
                    source_references_id,
                )
            )

            added_tile.extend(added)
            removed_tile.extend(removed)
            resource_id_added.extend(resource_id_added_)
            resource_id_merged.extend(resource_id_merged_)

            if (
                str(merge_resource_tile.tileid) in added
                and (self._get_uri_node_ids(merge_resource_tile) or (
                    str(merge_resource_tile.nodegroup.cardinality) == "1"
                ))
            ):
                base_tiles.append(merge_resource_tile)

        for merge_resource_tile in merge_resource_tiles:
            if (
                merge_resource_tile.parenttile_id is not None
                and str(merge_resource_tile.tileid) in added_tile
            ):
                if (
                    str(merge_resource_tile.parenttile_id) not in added_tile
                    and str(merge_resource_tile.parenttile_id) not in self._uri_tile_replacements
                    and not self._get_uri_node_ids(merge_resource_tile)
                ):
                    added_tile.remove(str(merge_resource_tile.tileid))
        return added_tile, removed_tile, resource_id_added, resource_id_merged

    def _process_merge_resource(
        self,
        resource: str,
        base_resource: str,
        base_tiles: list[Tile],
        excluded_tile_ids: list[str] | None = None,
    ):
        log_event_details(self.loadid, f"|Merging resource {resource}")
        if excluded_tile_ids is None:
            excluded_tile_ids = []
        merge_resource_tiles = self._order_tiles_parent_first(
            sorted(
                self._share_graph(Tile.objects.filter(resourceinstance=resource)),
                key=lambda tile: tile.sortorder or 0,
            )
        )
        for merge_resource_tile in merge_resource_tiles:
            if str(merge_resource_tile.tileid) in excluded_tile_ids:
                continue
            self._process_merge_tile(
                resource, merge_resource_tile, base_resource, base_tiles
            )
            if self._get_uri_node_ids(merge_resource_tile) or (
                str(merge_resource_tile.nodegroup.cardinality) == "1"
            ):
                for retained in self._share_graph(Tile.objects.filter(
                    tileid=merge_resource_tile.tileid, resourceinstance=base_resource
                )):
                    base_tiles.append(retained)

    @staticmethod
    def get_tiles_value():
        with connection.cursor() as cursor:
            cursor.execute(
                """select *
                from tiles
                where resourceinstanceid ='f4e3e7d5-7f70-32b6-8377-1ff48d60d91a' and nodegroupid='48d04315-747d-11ec-b195-0a9473e82189'"""
            )

            rows = cursor.fetchall()

            cursor.execute(
                """select *
                    from tiles
                    where tileid='721dcdf6-cfdb-43fa-9bf6-5ad990907932'"""
            )

            rows = cursor.fetchall()

    @staticmethod
    def _count_related_resources(resourceid: str) -> tuple[int, list[str]]:
        with connection.cursor() as cursor:
            cursor.execute(
                """(
                    SELECT
                        ri.name,
                        rxr.resourceinstanceidfrom AS related_resource_id
                    FROM resource_x_resource rxr
                    JOIN resource_instances ri
                        ON ri.resourceinstanceid = rxr.resourceinstanceidfrom
                    WHERE rxr.resourceinstanceidto = %s
                )
                UNION
                (
                    SELECT
                        ri.name,
                        rxr.resourceinstanceidto AS related_resource_id
                    FROM resource_x_resource rxr
                    JOIN resource_instances ri
                        ON ri.resourceinstanceid = rxr.resourceinstanceidto
                    WHERE rxr.resourceinstanceidfrom = %s
                );""",
                (resourceid, resourceid),
            )

            rows = cursor.fetchall()

            # Extract only related_resource_id column (index 1)
            related_ids = [row[1] for row in rows]

            return len(related_ids), related_ids

    def _get_tiles_info(self, merge_resources, base_resource, excluded_tile_ids):
        resource = Resource.objects.get(pk=base_resource)
        graph = Graph.objects.get(graphid=resource.graph_id)
        source_references_id = self._source_reference_nodeid(graph.graphid)
        node_group_ids: set[str] = set()
        tiles_per_nodegroup: dict[str, set[Tile]] = {}
        for merge_resource in merge_resources:
            merge_resource_tiles = self._share_graph(
                Tile.objects.filter(resourceinstance=merge_resource)
            )
            for merge_tile in merge_resource_tiles:
                if str(merge_tile.nodegroup.nodegroupid) not in tiles_per_nodegroup:
                    tiles_per_nodegroup[str(merge_tile.nodegroup.nodegroupid)] = set()

                node_group_ids.add(str(merge_tile.nodegroup.nodegroupid))
                tiles_per_nodegroup[str(merge_tile.nodegroup.nodegroupid)].add(
                    merge_tile
                )

        node_groups_to_return: set[str] = set(node_group_ids).union(
            set(tiles_per_nodegroup.keys())
        )
        node_group_details: list[dict[str, object]] = []
        for node_group_id in sorted(
            node_groups_to_return, key=self._get_nodegroup_preview_sort_key
        ):
            meta = self._get_nodegroup_preview_meta(node_group_id)
            nodegroup = meta["nodegroup"]
            branch_name = meta["branch_name"]
            card_name = meta["card_name"]

            tile_details: list[dict[str, str]] = []
            tile_set = tiles_per_nodegroup.get(str(node_group_id), set())
            for tile in sorted(tile_set, key=lambda t: str(t.tileid)):
                tiledata = []

                for nodeid, _ in self._get_ordered_tile_data_items(tile):
                    node = self.get_node(nodeid)
                    nod = models.Node.objects.get(pk=nodeid)
                    widget_label = self._get_widget_label(node, nod)
                    datatype = self.datatype_factory.get_instance(node.datatype)
                    if nodeid == source_references_id:
                        values = self.get_display_values_source_reference(
                            tile, node, datatype, None
                        )

                        for value in values:
                            tiledata.append(
                                (widget_label, value[0], value[1], value[2])
                            )
                    else:
                        tiledata.append(
                            (widget_label, datatype.get_display_value(tile, node))
                        )
                flag = "included"
                if str(tile.tileid) in excluded_tile_ids:
                    flag = "excluded"

                tile_details.append(
                    {
                        "tileId": str(tile.tileid),
                        "flag": flag,
                        "resourceId": str(tile.resourceinstance.resourceinstanceid),
                        "tiledata": tiledata,
                        "status": "Unknown",
                    }
                )

            node_group_details.append(
                {
                    "nodegroupId": str(node_group_id),
                    "name": card_name,
                    "branch_name": branch_name,
                    "tiles": tile_details,
                }
            )
        return node_group_details, source_references_id

    def update_tile_status(
        self,
        data,
        tile_ids_to_change,
        source_references_id,
        related_ids_pre_merge,
        list_of_source_references_ids,
    ):

        tile_ids_to_change = set(tile_ids_to_change)

        for ng in data:
            list_of_source_references_ids = [
                str(id) for id in list_of_source_references_ids
            ]
            related_ids_pre_merge = [str(id) for id in related_ids_pre_merge]

            for tile in ng["tiles"]:
                if tile["tileId"] in tile_ids_to_change:
                    tile["status"] = "added"
                else:
                    tile["status"] = "deleted"

                if ng["nodegroupId"] == source_references_id:
                    count = 0

                    for i, t in enumerate(tile["tiledata"]):
                        if (
                            t[2] not in related_ids_pre_merge
                            and t[2] in list_of_source_references_ids
                        ):
                            tile["tiledata"][i] = (t[0], t[1], "added")
                            count += 1
                        else:
                            tile["tiledata"][i] = (t[0], t[1], "deleted")

                    if count < len(tile["tiledata"]):
                        tile["status"] = "deleted"
                    else:
                        tile["status"] = "added"

        return data

    @staticmethod
    def _count_source_references(
        resourceid: str, excluded_tiles=None
    ) -> tuple[int, list[str]]:

        import json

        if excluded_tiles is None:
            excluded_tiles = []

        # if excluded_tiles is a string, try to parse it as JSON
        if isinstance(excluded_tiles, str):
            excluded_tiles = json.loads(excluded_tiles)

        # optional: enforce list
        if not isinstance(excluded_tiles, (list, tuple)):
            raise ValueError(f"excluded_tiles must be list, got {type(excluded_tiles)}")
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT DISTINCT
                    jsonb_path_query(tiledata::jsonb, '$.**.resourceId') #>> '{}' AS resource_id
                FROM tiles
                WHERE tiledata::text ILIKE %s
                and nodegroupid in (select nodegroupid
                FROM nodes
                where name= 'source_reference')
                AND resourceinstanceid = %s
                 AND tileid != ALL(%s::uuid[]);""",
                (
                    "%resourceId%",
                    resourceid,
                    excluded_tiles,
                ),
            )

            rows = cursor.fetchall()

            # Extract only related_resource_id column (index 1)
            related_ids = [row[0] for row in rows if row[0]]

            return len(related_ids), related_ids

    @staticmethod
    def _count_source_references_excluded_tiles(
        resourceid: str, excluded_tiles=None
    ) -> tuple[int, list[str]]:

        if excluded_tiles is None:
            excluded_tiles = []

        if isinstance(excluded_tiles, str):
            excluded_tiles = json.loads(excluded_tiles)

        excluded_tiles = list(excluded_tiles)

        with connection.cursor() as cursor:
            query = """SELECT DISTINCT
                jsonb_path_query(tiledata::jsonb, '$.**.resourceId') #>> '{}' AS resource_id
            FROM tiles
            WHERE tiledata::text ILIKE %s
            AND nodegroupid IN (
                SELECT nodegroupid
                FROM nodes
                WHERE name = 'source_reference'
            )
            AND resourceinstanceid = %s
            """

            params = ["%resourceId%", resourceid]

            # ONLY add filter if list is not empty
            if excluded_tiles:
                query += " AND tileid = ANY(%s::uuid[])"
                params.append(excluded_tiles)

            cursor.execute(query, params)

            rows = cursor.fetchall()
            related_ids = [row[0] for row in rows if row[0]]

            return len(related_ids), related_ids

    @staticmethod
    def _count_source_references_tile(tileid: str) -> tuple[int, list[str]]:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT DISTINCT
                    jsonb_path_query(tiledata::jsonb, '$.**.resourceId') #>> '{}' AS resource_id
                FROM tiles
                WHERE tiledata::text ILIKE %s
                AND tileid = %s;""",
                (
                    "%resourceId%",
                    tileid,
                ),
            )

            rows = cursor.fetchall()

            # Extract only related_resource_id column (index 1)
            related_ids = [row[0] for row in rows if row[0]]

            return len(set(related_ids)), list(set(related_ids))

    def _source_reference_nodeid(self, graphid) -> str | None:
        """The graph's source-reference node id, or None when the graph has none.

        None turns off source-reference counting; any other value is looked up as a node.
        """
        ids = self.get_source_references_ids(graphid)
        return str(ids[0]) if ids else None

    @staticmethod
    def get_source_references_ids(graphid):
        with connection.cursor() as cursor:
            cursor.execute(
                """select nodeid
                    from nodes
                    where nodes.name like 'source_reference' and nodes.graphid= %s """,
                (graphid,),
            )

            rows = cursor.fetchall()

            # Extract nodeids
            source_references_ids = [row[0] for row in rows]

            return source_references_ids

    def calculate_number_of_tiles_per_nodegroup_baseresource(
        self, resource, dict_counts, source_references_id, related_ids, prefix="_pre"
    ):
        name = str(resource) + prefix
        source_reference_card_name = None
        resource_tiles = list(models.TileModel.objects.filter(resourceinstance=resource))
        for tile in resource_tiles:
            card_name, node_group_id = self.get_name_card(tile)

            dict_counts.setdefault(card_name, {})
            dict_counts[card_name].setdefault(name, 0)

            if node_group_id != source_references_id:
                dict_counts[card_name][name] += 1
            else:
                dict_counts[card_name][name] = len(set(related_ids))
                source_reference_card_name = card_name

        return dict_counts, source_reference_card_name

    @staticmethod
    def update_dictionaries(
        dict_tobe_updated,
        card_name,
        name,
        related_ids,
        source_references_id,
        node_group_id,
        tile,
    ):
        source_reference_card_name = None
        # ensure card_name exists
        if card_name not in dict_tobe_updated:
            dict_tobe_updated[card_name] = {}

        # SOURCE REFERENCE CASE
        if node_group_id == source_references_id:
            dict_tobe_updated[card_name][name] = set(related_ids)
            source_reference_card_name = card_name

        # NORMAL CASE
        else:
            # ensure list exists
            if name not in dict_tobe_updated[card_name]:
                dict_tobe_updated[card_name][name] = []

            dict_tobe_updated[card_name][name].append(str(tile.tileid))
        return source_reference_card_name

    def build_dict_merge_resources_tiles_per_nodegroup(
        self,
        resource,
        dict_counts,
        dict_counts_excluded,
        source_references_id,
        related_ids,
        related_excluded_ids,
        excluded_tiles,
    ):
        name = str(resource)
        source_reference_card_name = None

        resource_tiles = list(models.TileModel.objects.filter(resourceinstance=resource))

        for tile in resource_tiles:
            card_name, node_group_id = self.get_name_card(tile)

            if str(tile.tileid) in excluded_tiles:
                temp_source_reference_card_name = self.update_dictionaries(
                    dict_counts_excluded,
                    card_name,
                    name,
                    related_excluded_ids,
                    source_references_id,
                    node_group_id,
                    tile,
                )
            else:
                temp_source_reference_card_name = self.update_dictionaries(
                    dict_counts,
                    card_name,
                    name,
                    related_ids,
                    source_references_id,
                    node_group_id,
                    tile,
                )

            if temp_source_reference_card_name is not None:
                source_reference_card_name = temp_source_reference_card_name

        return dict_counts, dict_counts_excluded, source_reference_card_name

    def calculate_number_added_deleted_merge_resource(
        self,
        post_base_tiles,
        dict_merge_resources,
        dict_merge_resources_excluded,
        dict_count,
        source_reference_card_name,
        pre_baseresource_reference_ids,
    ):

        if pre_baseresource_reference_ids is None:
            pre_baseresource_reference_ids = set()

        for card_name in dict_merge_resources:
            if card_name not in dict_count:
                dict_count[card_name] = {}
            for merge_resource in dict_merge_resources[card_name]:
                if card_name == source_reference_card_name:
                    total_tiles = len(dict_merge_resources[card_name][merge_resource])
                    added_tiles = len(
                        set(dict_merge_resources[card_name][merge_resource])
                        - set(pre_baseresource_reference_ids)
                    )
                    deleted_tiles = total_tiles - added_tiles
                    dict_count[card_name][merge_resource + "_added"] = added_tiles
                    dict_count[card_name][merge_resource + "_deleted"] = deleted_tiles
                else:
                    total_tiles = len(dict_merge_resources[card_name][merge_resource])
                    added_tiles = len(
                        set(dict_merge_resources[card_name][merge_resource])
                        & set(post_base_tiles)
                    )
                    deleted_tiles = total_tiles - added_tiles
                    dict_count[card_name][merge_resource + "_added"] = added_tiles
                    dict_count[card_name][merge_resource + "_deleted"] = deleted_tiles

        for card_name in dict_merge_resources_excluded:
            if card_name not in dict_count:
                dict_count[card_name] = {}
            for merge_resource in dict_merge_resources_excluded[card_name]:
                dict_count[card_name][merge_resource + "_excluded"] = len(
                    dict_merge_resources_excluded[card_name][merge_resource]
                )

        return dict_count

    @staticmethod
    def _normalize_counts(data):
        # 1. Collect all possible keys
        all_keys = set()
        for counts in data.values():
            all_keys.update(counts.keys())

        # 2. Build a new normalized dictionary
        normalized = {
            resource: {key: counts.get(key, 0) for key in all_keys}
            for resource, counts in data.items()
        }

        return normalized

    @load_data_async
    def run_bulk_task_async(self, request: HttpRequest):
        base_resource = request.POST.get("resourceBase", None)
        merge_resources = request.POST.get("mergeResources", "").split(",")
        excluded_tile_ids = request.POST.get("excluded_tile_ids", [])

        edit_task = tasks.bulk_data_merge_resources.apply_async(
            (
                self.userid,
                self.loadid,
                base_resource,
                merge_resources,
                excluded_tile_ids,
            ),
        )
        event = LoadEvent.objects.get(loadid=self.loadid)
        event.taskid = edit_task.task_id
        event.save()

    def run_load_task(
        self,
        userid: str,
        loadid: str,
        base_resource: str,
        merge_resources: list[str],
        excluded_tile_ids: list[str] | None = None,
    ):
        self._summary_card_name_cache = {}
        self._uri_tile_replacements = {}
        if not self.user:
            self.user = User.objects.get(pk=userid)

        excluded_tile_ids = self._excluded_tile_ids(excluded_tile_ids)
        database_merged = False
        try:
            with transaction.atomic():
                logger.warning(
                    f"Merge Resources started for {base_resource} with {', '.join(merge_resources)}"
                )
                log_event_details(
                    loadid,
                    f"|Merge Resources started for {base_resource} with {', '.join(merge_resources)}",
                )
                base_resource_tiles = self._share_graph(
                    Tile.objects.filter(resourceinstance=base_resource)
                )

                self._validate_single_cards(base_resource_tiles, merge_resources, excluded_tile_ids)
                self._validate_incoming_references(base_resource, merge_resources)
                internal_links = self._internal_links(
                    [base_resource, *merge_resources], excluded_tile_ids
                )
                total_merge_counts = []
                total_source_reference_counts = []
                resourceids_of_related_resources = set()
                resourceids_of_source_references = set()
                initial_nodegroup_details, source_references_id = self._get_tiles_info(
                    merge_resources, base_resource, excluded_tile_ids
                )
                # count related resources base before merge
                count_of_related_resources, related_ids = self._count_related_resources(
                    base_resource
                )
                resourceids_of_related_resources.update(related_ids)
                total_merge_counts.append((base_resource, count_of_related_resources))
                # count source references base before merge
                count_of_source_references, related_ids = self._count_source_references(
                    base_resource
                )
                related_ids_pre_merge = [str(id) for id in related_ids]
                resourceids_of_source_references.update(related_ids)
                total_source_reference_counts.append(
                    (base_resource, count_of_source_references)
                )
                dict_counts = {}

                dict_counts, source_reference_card_name = (
                    self.calculate_number_of_tiles_per_nodegroup_baseresource(
                        base_resource,
                        dict_counts,
                        source_references_id,
                        related_ids_pre_merge,
                        "_pre",
                    )
                )
                dict_merge_resources = {}
                dict_merge_resources_excluded = {}
                for merge_resource in merge_resources:
                    # count related resources merge resource
                    count_of_related_resources, related_ids = (
                        self._count_related_resources(merge_resource)
                    )
                    resourceids_of_related_resources.update(related_ids)
                    total_merge_counts.append(
                        (merge_resource, count_of_related_resources)
                    )

                    # count source references merge resource
                    count_of_source_references, related_ids = (
                        self._count_source_references(
                            merge_resource, excluded_tiles=excluded_tile_ids
                        )
                    )

                    _, related_ids_excluded = (
                        self._count_source_references_excluded_tiles(
                            merge_resource, excluded_tiles=excluded_tile_ids
                        )
                    )
                    (
                        dict_merge_resources,
                        dict_merge_resources_excluded,
                        source_reference_card_name,
                    ) = self.build_dict_merge_resources_tiles_per_nodegroup(
                        merge_resource,
                        dict_merge_resources,
                        dict_merge_resources_excluded,
                        source_references_id,
                        related_ids,
                        related_ids_excluded,
                        excluded_tile_ids,
                    )
                    resourceids_of_source_references.update(related_ids)
                    total_source_reference_counts.append(
                        (merge_resource, count_of_source_references)
                    )

                    self._process_merge_resource(
                        merge_resource,
                        base_resource,
                        base_resource_tiles,
                        excluded_tile_ids,
                    )

                log_event_details(loadid, "|Done, deleting old resources...")
                logger.warning("Done, deleting old resources...")

                for merge_resource in merge_resources:
                    relations = list(
                        ResourceXResource.objects.filter(**{RXR_TO_FIELD: merge_resource})
                    )
                    # Rows made in the Related Resources manager have no tile:
                    # there is no tile data to rewrite, but the row is still re-pointed below.
                    relation_tile_ids = dict.fromkeys(
                        tile_id
                        for tile_id in (self._rxr_value(rxr, RXR_TILE_FIELD) for rxr in relations)
                        if tile_id is not None
                    )
                    for relation_tile_id in relation_tile_ids:
                        relation_tile = Tile.objects.get(tileid=relation_tile_id)
                        infoTiledata = self._get_tile_data(relation_tile)

                        for key in infoTiledata:
                            if isinstance(infoTiledata[key], list):
                                for resources in infoTiledata[key]:
                                    if "resourceId" in resources:
                                        if resources["resourceId"] == merge_resource:
                                            resources["resourceId"] = base_resource
                            elif isinstance(infoTiledata[key], dict):
                                if infoTiledata[key].get("resourceId") == merge_resource:
                                    infoTiledata[key]["resourceId"] = base_resource

                        relation_tile.data = infoTiledata
                        self._tile_save(relation_tile)

                    for rxr in relations:
                        setattr(
                            rxr,
                            RXR_TO_FIELD,
                            Resource.objects.get(pk=base_resource),
                        )
                        self._resource_x_resource_save(rxr)

                    result = self._share_graph(Tile.objects.filter(resourceinstance=merge_resource))

                    for tile in result:
                        tile.data = {}
                        self._tile_save(tile)

                    for rxr in ResourceXResource.objects.filter(
                        **{RXR_FROM_FIELD: merge_resource}
                    ):
                        if self._rxr_value(rxr, RXR_TILE_FIELD) is None:
                            # A Related Resources manager link moves to the base;
                            # one that now points base -> base is dropped by _drop_internal_links.
                            setattr(rxr, RXR_FROM_FIELD, Resource.objects.get(pk=base_resource))
                            self._resource_x_resource_save(rxr)
                        else:
                            self._resource_x_resource_delete(rxr)
                    _ = GeoJSONGeometry.objects.filter(
                        resourceinstance=merge_resource
                    ).delete()
                    tiles = self._share_graph(Tile.objects.filter(resourceinstance=merge_resource))

                    self.get_tiles_value()
                    for tile in tiles:
                        self._tile_delete(tile)

                    self.get_tiles_value()
                    self._resource_delete(Resource.objects.get(pk=merge_resource))

                    self.get_tiles_value()
                self._drop_internal_links(base_resource, internal_links)
                # count related resources base after merge
                count_of_related_resources, _ = self._count_related_resources(
                    base_resource
                )

                post_merge_tiles = [
                    str(tile)
                    for tile in models.TileModel.objects.filter(
                        resourceinstance=base_resource
                    ).values_list("tileid", flat=True)
                ]

                total_merge_counts.append((base_resource, count_of_related_resources))
                # calulate total unique related resources among all resources
                total_merge_counts.append(
                    ("Total Related Resources", len(resourceids_of_related_resources))
                )
                # count source references base after merge
                count_of_source_references, related_ids = self._count_source_references(
                    base_resource
                )

                final_data = self.update_tile_status(
                    initial_nodegroup_details,
                    post_merge_tiles,
                    source_references_id,
                    related_ids_pre_merge,
                    related_ids,
                )

                dict_counts, source_reference_card_name = (
                    self.calculate_number_of_tiles_per_nodegroup_baseresource(
                        base_resource,
                        dict_counts,
                        source_references_id,
                        related_ids,
                        "_post",
                    )
                )
                dict_counts = self.calculate_number_added_deleted_merge_resource(
                    post_merge_tiles,
                    dict_merge_resources,
                    dict_merge_resources_excluded,
                    dict_counts,
                    source_reference_card_name,
                    related_ids_pre_merge,
                )
                dict_counts_normalized = self._normalize_counts(dict_counts)
                total_source_reference_counts.append(
                    (base_resource, count_of_source_references)
                )
                # calulate total unique source references among all resources
                total_source_reference_counts.append(
                    ("Total Source References", len(resourceids_of_source_references))
                )

                event = LoadEvent.objects.get(loadid=loadid)
                event.status = "completed"
                event.load_end_time = datetime.now()
                event.save()
                event.refresh_from_db()

                log_event_details(loadid, "|Done, Indexing...")
                logger.warning("Done, indexing...")
                change_summary = self._build_change_summary(base_resource)

                # Add merge counts to the summary
                change_summary["mergeCounts"] = [
                    {"resource": r, "relatedCount": c} for r, c in total_merge_counts
                ]
                # Add merge counts to the summary
                change_summary["mergeCounts"] = [
                    {"resource": r, "relatedCount": c} for r, c in total_merge_counts
                ]
                # Add source reference counts to the summary
                change_summary["sourceReferenceCounts"] = [
                    {"resource": r, "sourceReferenceCount": c}
                    for r, c in total_source_reference_counts
                ]
                # Source values dropped because a single-value card kept its base value.
                # Only ids and node names: values can be large (geometry), and undo uses the edit log.
                change_summary["keptBaseValues"] = [
                    {key: kept[key] for key in ("nodeId", "node", "baseTile", "sourceTile", "sourceResource")}
                    for kept in getattr(self, "_kept_base_values", [])
                ]
                # Links between cluster members, which would otherwise point the base at itself.
                change_summary["droppedInternalLinks"] = list(getattr(self, "_dropped_internal_links", []))
                if any(change_summary.values()):
                    load_details = event.load_details or {}
                    load_details["changeSummary"] = change_summary
                    load_details["finalData"] = final_data
                    load_details["dictCounts"] = dict_counts_normalized
                    load_details["userNameMerge"] = self.user.username
                    event.load_details = load_details
                self._refresh_geometry_cache(loadid)
                event.status = "unindexed"
                event.indexed_time = None
                event.complete = True
                event.successful = False
                event.save()
            database_merged = True
            self._refresh_resource_indexes(loadid)
            log_event_details(loadid, "|Done")
            event.status = "indexed"
            event.indexed_time = datetime.now()
            event.successful = True
            event.save()
            logger.warning("Merge Resources completed")
            return {"success": True, "data": "done"}
        except Exception as e:
            logger.exception("Exception occurred")

            event = LoadEvent.objects.get(loadid=loadid)
            event.status = "unindexed" if database_merged else "failed"
            event.successful = False
            event.error_message = str(e)
            event.load_end_time = datetime.now()
            event.save()

            print("Unable to edit staged data: {}".format(str(e)))
            return {
                "success": False,
                "data": {
                    "title": "Error",
                    "message": "Unable to edit staged data: {}".format(str(e)),
                },
            }
