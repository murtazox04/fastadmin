import inspect
import logging
import re
from enum import Enum
from typing import Any
from uuid import UUID

from fastadmin.models.base import InlineModelAdmin, ModelAdmin
from fastadmin.models.schemas import ModelFieldWidgetSchema, WidgetType
from fastadmin.settings import settings

try:
    from bson import ObjectId
    from bson.errors import InvalidId
except ImportError:
    ObjectId = None  # type: ignore # noqa: PGH003
    InvalidId = None  # type: ignore # noqa: PGH003

try:
    from motor.motor_asyncio import AsyncIOMotorCollection
except ImportError:
    AsyncIOMotorCollection = None  # type: ignore # noqa: PGH003

try:
    import beanie
    from beanie import Document as BeanieDocument
except ImportError:
    beanie = None
    BeanieDocument = None

try:
    from pydantic import BaseModel
    from pydantic.fields import FieldInfo
except ImportError:
    BaseModel = None  # type: ignore # noqa: PGH003
    FieldInfo = None  # type: ignore # noqa: PGH003

logger = logging.getLogger(__name__)


class MongoMixin:
    """Mixin for MongoDB support (Motor/Beanie)"""

    def __init__(
        self,
        model_cls: Any,
        collection: AsyncIOMotorCollection | None = None,
    ):
        """
        Initialize the MongoModelAdmin.

        :param model_cls: Pydantic model or Beanie Document class.
        :param collection: AsyncIOMotorCollection (required if model_cls is just Pydantic).
        """
        self.model_cls = model_cls
        self.collection = collection

        # Smart Adapter Logic
        if BeanieDocument and issubclass(model_cls, BeanieDocument):
            # ODM Mode
            self.is_beanie = True
            if self.collection is None:
                # Beanie models have get_motor_collection()
                self.collection = model_cls.get_motor_collection()
        else:
            # Raw Mode
            self.is_beanie = False
            if self.collection is None:
                raise ValueError(
                    "For raw Pydantic models, you must provide a 'collection' argument (AsyncIOMotorCollection)."
                )

        if not self.collection:
            raise ValueError("Could not determine MongoDB collection.")

        super().__init__(model_cls)

    @staticmethod
    def get_model_pk_name(orm_model_cls: Any) -> str:
        """Get the primary key name. For MongoDB, usually '_id'."""
        # Check for Beanie
        if BeanieDocument and issubclass(orm_model_cls, BeanieDocument):
            return (
                str(orm_model_cls.id.name) if hasattr(orm_model_cls, "id") else "_id"
            )  # Beanie usually aliases _id to id

        # Check for Pydantic field alias
        if hasattr(orm_model_cls, "model_fields"):  # Pydantic v2
            for name, field in orm_model_cls.model_fields.items():
                if field.alias == "_id":
                    return name
                if name == "id":
                    return name
        return "_id"  # Default fallback

    def get_model_fields_with_widget_types(
        self,
        with_m2m: bool | None = None,
        with_upload: bool | None = None,
    ) -> list[ModelFieldWidgetSchema]:
        """Inspect Pydantic model and map to WidgetTypes."""
        fields = []

        # Pydantic v2 support
        model_fields = {}
        if hasattr(self.model_cls, "model_fields"):
            model_fields = self.model_cls.model_fields
        elif hasattr(self.model_cls, "__fields__"):  # Pydantic v1 compatibility
            model_fields = self.model_cls.__fields__

        for field_name, field_info in model_fields.items():
            # Basic attributes
            # In Pydantic v2 field_info is FieldInfo. In v1 it's ModelField.
            # We assume v2 based on context.

            annotation = field_info.annotation

            # Handle Optional
            if hasattr(annotation, "__origin__") and annotation.__origin__ in (
                type(None),
                re.Pattern,
            ):  # UnionType check is tricky in some python versions
                # Simply unwrap optional if possible
                args = getattr(annotation, "__args__", [])
                if args:
                    annotation = next((a for a in args if a is not type(None)), annotation)

            # Default / Required
            required = field_info.is_required()

            # Readonly check
            is_pk = field_name == self.get_model_pk_name(self.model_cls) or field_info.alias == "_id"
            is_immutable = is_pk and field_name not in self.readonly_fields

            # Type Mapping
            form_widget_type = WidgetType.Input
            filter_widget_type = WidgetType.Input
            form_widget_props = {
                "required": required,
                "disabled": field_name in self.readonly_fields,
                "readOnly": field_name in self.readonly_fields,
            }
            filter_widget_props = {"required": False}

            # Map Python types to Widgets
            if annotation is int or annotation is float:
                form_widget_type = WidgetType.InputNumber
                filter_widget_type = WidgetType.InputNumber
            elif annotation is bool:
                form_widget_type = WidgetType.Switch
                form_widget_props["required"] = False
                filter_widget_type = WidgetType.RadioGroup
                filter_widget_props["options"] = [
                    {"label": "Yes", "value": True},
                    {"label": "No", "value": False},
                ]
            elif annotation is str:
                form_widget_type = WidgetType.Input
                if getattr(field_info, "max_length", None) and field_info.max_length > 255:
                    form_widget_type = WidgetType.TextArea
            elif hasattr(annotation, "__name__") and annotation.__name__ == "datetime":
                form_widget_type = WidgetType.DateTimePicker
                form_widget_props["format"] = settings.ADMIN_DATETIME_FORMAT
                filter_widget_type = WidgetType.RangePicker
                filter_widget_props["format"] = settings.ADMIN_DATETIME_FORMAT
                filter_widget_props["showTime"] = True
            elif hasattr(annotation, "__name__") and annotation.__name__ == "date":
                form_widget_type = WidgetType.DatePicker
                form_widget_props["format"] = settings.ADMIN_DATE_FORMAT
                filter_widget_type = WidgetType.RangePicker
                filter_widget_props["format"] = settings.ADMIN_DATE_FORMAT
            elif hasattr(annotation, "__origin__") and annotation.__origin__ is list:
                # List of strings?
                args = getattr(annotation, "__args__", [])
                if args and args[0] is str:
                    form_widget_type = WidgetType.Select
                    form_widget_props["mode"] = "tags"
            elif inspect.isclass(annotation) and issubclass(annotation, Enum):
                form_widget_type = WidgetType.Select
                form_widget_props["options"] = [{"label": e.name, "value": e.value} for e in annotation]
                filter_widget_type = WidgetType.Select
                filter_widget_props["options"] = [{"label": e.name, "value": e.value} for e in annotation]

            # Overrides
            form_widget_type, form_widget_props = self.formfield_overrides.get(
                field_name, (form_widget_type, form_widget_props)
            )

            # Checks for lists/upload/m2m
            is_m2m = False  # MongoDB usually embeds, but if we have specific logic
            is_upload = form_widget_type == WidgetType.Upload

            if with_m2m is not None and not with_m2m and is_m2m:
                continue
            if with_m2m is not None and with_m2m and not is_m2m:
                continue
            if with_upload is not None and not with_upload and is_upload:
                continue
            if with_upload is not None and with_upload and not is_upload:
                continue

            fields.append(
                ModelFieldWidgetSchema(
                    name=field_name,
                    column_name=field_info.alias or field_name,
                    is_m2m=is_m2m,
                    is_pk=is_pk,
                    is_immutable=is_immutable,
                    form_widget_type=form_widget_type,
                    form_widget_props=form_widget_props,
                    filter_widget_type=filter_widget_type,
                    filter_widget_props=filter_widget_props,
                )
            )
        return fields

    def _convert_id(self, id: Any) -> Any:
        """Convert ID to ObjectId if possible."""
        if isinstance(id, str) and ObjectId.is_valid(id):
            return ObjectId(id)
        return id

    async def orm_get_list(
        self,
        offset: int | None = None,
        limit: int | None = None,
        search: str | None = None,
        sort_by: str | None = None,
        filters: dict | None = None,
    ) -> tuple[list[Any], int]:
        query = {}

        # 1. Filters
        if filters:
            for key_tuple, value in filters.items():
                field_name, condition = key_tuple
                db_field = field_name
                # Map field name to alias if needed?
                # Pydantic alias handling might be needed here.
                # Assuming field_name matches DB field for now or is cleaned up.

                # Handle ID conversion
                if field_name == "_id" or field_name.endswith("_id") or field_name == "id":
                    value = self._convert_id(value)

                if condition == "exact":
                    query[db_field] = value
                elif condition == "icontains":
                    query[db_field] = {"$regex": str(value), "$options": "i"}
                elif condition == "contains":
                    query[db_field] = {"$regex": str(value)}
                elif condition == "gt":
                    query[db_field] = {"$gt": value}
                elif condition == "gte":
                    query[db_field] = {"$gte": value}
                elif condition == "lt":
                    query[db_field] = {"$lt": value}
                elif condition == "lte":
                    query[db_field] = {"$lte": value}
                elif condition == "in":
                    if isinstance(value, list):
                        query[db_field] = {"$in": [self._convert_id(v) for v in value]}
                    else:
                        query[db_field] = {"$in": [value]}

        # 2. Search
        if search and self.search_fields:
            search_query = []
            for field in self.search_fields:
                search_query.append({field: {"$regex": str(search), "$options": "i"}})
            if search_query:
                if query:
                    query = {"$and": [query, {"$or": search_query}]}
                else:
                    query = {"$or": search_query}

        # 3. Execute
        if self.is_beanie:
            # Beanie
            qs = self.model_cls.find(query)
            if sort_by:
                qs = qs.sort(sort_by)
            elif self.ordering:
                qs = qs.sort(*self.ordering)

            total = await qs.count()

            if offset is not None:
                qs = qs.skip(offset)
            if limit is not None:
                qs = qs.limit(limit)

            objs = await qs.to_list()
        else:
            # Motor
            cursor = self.collection.find(query)

            if sort_by:
                direction = 1
                if sort_by.startswith("-"):
                    direction = -1
                    sort_by = sort_by[1:]
                cursor = cursor.sort(sort_by, direction)
            elif self.ordering:
                sort_list = []
                for o in self.ordering:
                    direction = 1
                    if o.startswith("-"):
                        direction = -1
                        o = o[1:]
                    sort_list.append((o, direction))
                cursor = cursor.sort(sort_list)

            total = await self.collection.count_documents(query)

            if offset is not None:
                cursor = cursor.skip(offset)
            if limit is not None:
                cursor = cursor.limit(limit)

            raw_objs = await cursor.to_list(length=limit if limit else 1000)
            # Convert raw dicts to Pydantic models
            objs = [self.model_cls(**o) for o in raw_objs]

        return objs, total

    async def orm_get_obj(self, id: UUID | int | str) -> Any | None:
        obj_id = self._convert_id(id)

        if self.is_beanie:
            return await self.model_cls.get(obj_id)
        else:
            raw_obj = await self.collection.find_one({"_id": obj_id})
            if raw_obj:
                return self.model_cls(**raw_obj)
            return None

    async def orm_save_obj(self, id: UUID | Any | None, payload: dict) -> Any:
        # Prepare payload
        # Convert _id if present in payload (rare for save)

        if self.is_beanie:
            if id:
                obj = await self.model_cls.get(self._convert_id(id))
                if not obj:
                    return None
                # Update fields
                for k, v in payload.items():
                    setattr(obj, k, v)
                await obj.save()
                return obj
            else:
                obj = self.model_cls(**payload)
                await obj.create()
                return obj
        else:
            if id:
                obj_id = self._convert_id(id)
                # Filter out _id from payload to avoid immutable field error
                payload.pop("_id", None)

                await self.collection.update_one({"_id": obj_id}, {"$set": payload})
                # Refetch to return full object
                raw_obj = await self.collection.find_one({"_id": obj_id})
                return self.model_cls(**raw_obj) if raw_obj else None
            else:
                result = await self.collection.insert_one(payload)
                # Refetch
                raw_obj = await self.collection.find_one({"_id": result.inserted_id})
                return self.model_cls(**raw_obj) if raw_obj else None

    async def orm_delete_obj(self, id: UUID | int) -> None:
        obj_id = self._convert_id(id)

        if self.is_beanie:
            obj = await self.model_cls.get(obj_id)
            if obj:
                await obj.delete()
        else:
            await self.collection.delete_one({"_id": obj_id})

    async def orm_get_m2m_ids(self, obj: Any, field: str) -> list[int | UUID]:
        # MongoDB usually embeds lists, but if we treat a List[ObjectId] as M2M
        val = getattr(obj, field, [])
        if isinstance(val, list):
            return [str(v) for v in val]
        return []

    async def orm_save_m2m_ids(self, obj: Any, field: str, ids: list[int | UUID]) -> None:
        # Update the list field
        # We need to save the object again
        setattr(obj, field, ids)
        # Logic to persist depends on if we already have a save method.
        # fastadmin calls orm_save_m2m_ids AFTER orm_save_obj.
        # For Mongo, we should update the document.

        pk_name = self.get_model_pk_name(self.model_cls)
        obj_id = getattr(obj, pk_name)

        if self.is_beanie:
            await obj.save()
        else:
            await self.collection.update_one({"_id": obj_id}, {"$set": {field: ids}})

    async def orm_save_upload_field(self, obj: Any, field: str, base64: str) -> None:
        # Similar to m2m, just update the field
        setattr(obj, field, base64)
        pk_name = self.get_model_pk_name(self.model_cls)
        obj_id = getattr(obj, pk_name)

        if self.is_beanie:
            await obj.save()
        else:
            await self.collection.update_one({"_id": obj_id}, {"$set": {field: base64}})


class MongoModelAdmin(MongoMixin, ModelAdmin):
    """Mongo Model Admin"""


class MongoInlineModelAdmin(MongoMixin, InlineModelAdmin):
    """Mongo Inline Model Admin"""


# Alias for the user request
MongoModelView = MongoModelAdmin
