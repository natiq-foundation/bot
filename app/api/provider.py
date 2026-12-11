from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

import httpx

from app.api.client import APIClient
from app.cache.quran import QuranCache
from app.core.config import get_settings
from app.schemas.ayah import Ayah

logger = logging.getLogger(__name__)


class NatiqProvider:
    def __init__(
        self,
        client: APIClient,
        cache: QuranCache,
    ) -> None:
        self._client = client
        self._cache = cache
        self._settings = get_settings()
        self._takhtit_uuids: list[str] | None = None
        self._resolved_mushaf: str | None = None
        self._resolved_mushaf_id: str | None = None

    async def _get_with_retry(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        retries: int = 3,
    ) -> Any:
        last_error: Exception | None = None

        for attempt in range(retries):
            try:
                return await self._client.get(
                    endpoint,
                    params=params,
                )
            except httpx.HTTPError as exc:
                last_error = exc

                logger.warning(
                    "Request failed %s attempt %s/%s: %s",
                    endpoint,
                    attempt + 1,
                    retries,
                    exc,
                )

                await asyncio.sleep(2**attempt)

        raise RuntimeError(f"Request failed: {endpoint}") from last_error

    @staticmethod
    def _extract_list(payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            return payload

        if isinstance(payload, dict):
            return payload.get("results") or payload.get("data") or []

        return []

    @staticmethod
    def _item_id(item: dict[str, Any]) -> str | None:
        # New API uses `id`; keep `uuid` for backward compatibility.
        value = item.get("id")
        if not isinstance(value, str) or not value:
            value = item.get("uuid")
        return value if isinstance(value, str) and value else None

    async def _resolve_mushaf_param(self) -> str:
        """Resolve the configured mushaf to the new `rasm_ol_mushaf` value.

        The new API expects a rasm/mushaf identifier (e.g. "u"). Older configs
        may still use names like "hafs" or an id, so we resolve via /mushafs/.
        """
        if self._resolved_mushaf is not None:
            return self._resolved_mushaf

        configured = (self._settings.QURAN_MUSHAF or "").strip() or "u"
        try:
            response = await self._get_with_retry("/mushafs/")
            mushafs = self._extract_list(response.json())
        except Exception as exc:
            logger.warning(
                "Failed to resolve mushaf %r, using as-is: %s", configured, exc
            )
            self._resolved_mushaf = configured
            return configured

        chosen: dict[str, Any] | None = None
        configured_lower = configured.lower()
        for item in mushafs:
            if not isinstance(item, dict):
                continue
            slug = str(item.get("slug") or "").lower()
            name = str(item.get("name") or "").lower()
            item_id = str(item.get("id") or "")
            if configured_lower in {slug, name, item_id.lower()}:
                chosen = item
                break

        if chosen is None:
            # Common alias: "hafs" maps to the Uthmani/Hafs rasm in this API.
            if configured_lower in {"hafs", "uthmani"}:
                for item in mushafs:
                    if (
                        isinstance(item, dict)
                        and str(item.get("slug") or "").lower() == "u"
                    ):
                        chosen = item
                        break
            if chosen is None:
                for item in mushafs:
                    if isinstance(item, dict) and item.get("is_primary"):
                        chosen = item
                        break
            if chosen is None and mushafs and isinstance(mushafs[0], dict):
                chosen = mushafs[0]

        resolved = (
            str(chosen.get("slug") or chosen.get("id") or configured)
            if isinstance(chosen, dict)
            else configured
        )
        resolved_id = str(chosen.get("id") or "") if isinstance(chosen, dict) else ""
        logger.info("Resolved mushaf %r -> %r", configured, resolved)
        self._resolved_mushaf = resolved
        self._resolved_mushaf_id = resolved_id or None
        return resolved

    async def _list_takhtit_uuids(self) -> list[str]:
        if self._takhtit_uuids is not None:
            return self._takhtit_uuids

        mushaf = await self._resolve_mushaf_param()
        data = None
        # New API currently accepts the mushaf ID for takhtits; try resolved ID,
        # then slug, then unfiltered (and filter client-side) for compatibility.
        for candidate in (self._resolved_mushaf_id, mushaf, None):
            try:
                params = {"rasm_ol_mushaf": candidate} if candidate else None
                response = await self._get_with_retry("/takhtits/", params=params)
                data = response.json()
                break
            except Exception:
                data = None
                continue
        if data is None:
            response = await self._get_with_retry("/takhtits/")
            data = response.json()

        uuids: list[str] = []
        items = self._extract_list(data)
        # If we fell back to an unfiltered list, keep only matching mushaf when possible.
        mushaf_id = self._resolved_mushaf_id
        if mushaf_id and any(
            isinstance(i, dict) and i.get("rasm_ol_mushaf") for i in items
        ):
            items = [
                i
                for i in items
                if isinstance(i, dict) and i.get("rasm_ol_mushaf") == mushaf_id
            ]
        for item in items:
            if isinstance(item, dict):
                u = self._item_id(item)
                if u:
                    uuids.append(u)

        if not uuids:
            logger.warning("No takhtits found from /takhtits/")
        else:
            logger.info("Found %s takhtit uuids", len(uuids))

        self._takhtit_uuids = uuids
        return uuids

    async def list_ayahs(self) -> list[dict[str, Any]]:
        logger.info("Loading ayahs...")

        mushaf = await self._resolve_mushaf_param()
        results: list[dict[str, Any]] = []
        offset = 0
        limit = 200

        while True:
            response = await self._get_with_retry(
                "/ayahs/",
                params={
                    "rasm_ol_mushaf": mushaf,
                    "offset": offset,
                    "limit": limit,
                },
            )

            items = self._extract_list(response.json())

            if not items:
                break

            results.extend(items)
            logger.info("Loaded %s ayahs", len(results))

            if len(items) < limit:
                break

            offset += len(items)

        logger.info("Finished loading %s ayahs", len(results))
        return results

    async def list_takhtits(self) -> list[dict[str, Any]]:
        logger.info("Loading takhtits...")

        uuids = await self._list_takhtit_uuids()
        if not uuids:
            return []

        # Takhtits may cover only part of the Quran each, so all of them must
        # be merged to build complete page/juz metadata for every ayah.
        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        for takhtit_uuid in uuids:
            offset = 0
            limit = 200

            while True:
                response = await self._get_with_retry(
                    f"/takhtits/{takhtit_uuid}/ayahs_breakers/",
                    params={"offset": offset, "limit": limit},
                )

                items = self._extract_list(response.json())
                if not items:
                    break

                added = 0
                for item in items:
                    # New API returns `id` (ayah id) and also `ayah_number`; keep both.
                    item_uuid = self._item_id(item) or item.get("ayah_id")
                    if isinstance(item_uuid, str) and item_uuid:
                        if item_uuid in seen:
                            continue
                        seen.add(item_uuid)
                    else:
                        # No stable id; still append (cannot dedupe reliably).
                        item_uuid = None

                    # Normalize to the bot's internal shape (uuid/surah/ayah).
                    normalized = dict(item)
                    if item_uuid:
                        normalized.setdefault("uuid", item_uuid)
                    if (
                        "ayah" not in normalized
                        and normalized.get("ayah_number") is not None
                    ):
                        normalized["ayah"] = normalized.get("ayah_number")
                    if (
                        "surah" not in normalized
                        and normalized.get("surah_number") is not None
                    ):
                        normalized["surah"] = normalized.get("surah_number")

                    results.append(normalized)
                    added += 1

                logger.info("Loaded %s takhtits", len(results))

                if added == 0:
                    logger.warning(
                        "Repeated takhtit page detected for uuid=%s",
                        takhtit_uuid,
                    )
                    break

                if len(items) < limit:
                    break

                offset += len(items)

        logger.info("Finished loading %s takhtits", len(results))
        return results

    async def list_surahs(self) -> list[dict[str, Any]]:
        logger.info("Loading surahs...")

        mushaf = await self._resolve_mushaf_param()
        response = await self._get_with_retry(
            "/surahs/",
            params={
                "rasm_ol_mushaf": mushaf,
            },
        )

        surahs = self._extract_list(response.json())

        logger.info("Loaded %s surahs", len(surahs))
        return surahs

    async def list_translations(self) -> list[dict[str, Any]]:
        try:
            mushaf = await self._resolve_mushaf_param()
            response = await self._get_with_retry(
                "/translations/",
                params={
                    "language": self._settings.QURAN_TRANSLATION_LANGUAGE,
                    "rasm_ol_mushaf": mushaf,
                },
            )

            translations = self._extract_list(response.json())

            if not translations:
                logger.warning("No translations found")
                return []

            selected = None
            wanted = (self._settings.QURAN_TRANSLATOR or "").strip().lower()

            if wanted:
                for item in translations:
                    translator = item.get("translator", {})
                    name = (
                        translator.get("name") if isinstance(translator, dict) else None
                    )
                    if isinstance(name, str) and name.lower() == wanted:
                        selected = item
                        break

            if selected is None:
                selected = translations[0]

            translation_uuid = self._item_id(selected)

            if not translation_uuid:
                return []

            results: list[dict[str, Any]] = []
            offset = 0
            limit = 200

            while True:
                response = await self._get_with_retry(
                    f"/translations/{translation_uuid}/ayahs/",
                    params={
                        "offset": offset,
                        "limit": limit,
                    },
                )

                items = self._extract_list(response.json())

                if not items:
                    break

                # Normalize to internal shape: ayah_uuid/text
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    ayah_uuid = it.get("ayah_uuid") or it.get("ayah_id")
                    if ayah_uuid and "ayah_uuid" not in it:
                        it["ayah_uuid"] = ayah_uuid
                    results.append(it)

                if len(items) < limit:
                    break

                offset += len(items)

            logger.info("Finished loading %s translations", len(results))
            return results

        except httpx.HTTPError as exc:
            logger.warning("Translation loading failed: %s", exc)
            return []

    def _get_ayah_metadata(self, ayah: dict[str, Any]) -> dict[str, Any]:
        ayah_uuid = ayah.get("uuid") or ayah.get("id")

        if ayah_uuid:
            metadata = self._cache.takhtit_map.get(ayah_uuid)
            if metadata:
                # Normalize takhtit metadata keys (new API uses ayah_number/surah_number).
                normalized = dict(metadata)
                if (
                    "ayah" not in normalized
                    and normalized.get("ayah_number") is not None
                ):
                    normalized["ayah"] = normalized.get("ayah_number")
                if (
                    "surah" not in normalized
                    and normalized.get("surah_number") is not None
                ):
                    normalized["surah"] = normalized.get("surah_number")
                # Merge in embedded breakers/surah as fallback for missing fields.
                embedded = self._extract_ayah_breakers(ayah)
                for k, v in embedded.items():
                    normalized.setdefault(k, v)
                return normalized

        # Fall back to the position data embedded in the ayah itself
        # (breakers + surah object) so page lookups never go empty.
        return self._extract_ayah_breakers(ayah)

    @staticmethod
    def _extract_ayah_breakers(ayah: dict[str, Any]) -> dict[str, Any]:
        metadata: dict[str, Any] = {}

        number = ayah.get("number")
        if number is not None:
            metadata["ayah"] = number

        surah = ayah.get("surah")
        if isinstance(surah, dict):
            surah_id = surah.get("uuid") or surah.get("id")
            if surah_id:
                metadata["surah_uuid"] = surah_id
            if surah.get("number") is not None:
                metadata["surah"] = surah["number"]

        # New API may provide surah id only at top level.
        if ayah.get("surah_id") and "surah_uuid" not in metadata:
            metadata["surah_uuid"] = ayah["surah_id"]

        # New API sometimes provides surah_number at top level.
        if ayah.get("surah_number") is not None and "surah" not in metadata:
            metadata["surah"] = ayah["surah_number"]

        # Some takhtit/embedded payloads use surah_id only.
        if ayah.get("surah_id") and "surah_uuid" not in metadata:
            metadata["surah_uuid"] = ayah["surah_id"]

        breakers = ayah.get("breakers")
        if isinstance(breakers, list):
            for breaker in breakers:
                if not isinstance(breaker, dict):
                    continue

                name = breaker.get("name")
                value = breaker.get("number")

                if (
                    name in {"page", "juz", "hizb", "ruku", "manzil"}
                    and value is not None
                ):
                    metadata[name] = int(value)

        return metadata

    def _resolve_surah(self, metadata: dict[str, Any]) -> dict[str, Any]:
        surah_uuid = metadata.get("surah_uuid") or metadata.get("surah_id")

        if surah_uuid:
            surah = self._cache.surah_uuid_map.get(surah_uuid)
            if surah:
                return surah

        surah_number = metadata.get("surah")
        if surah_number is None:
            surah_number = metadata.get("surah_number")

        if surah_number is None:
            return {}

        return self._cache.surah_map.get(int(surah_number), {})

    @staticmethod
    def _get_surah_name(surah: dict[str, Any]) -> str:
        names = surah.get("names")

        if isinstance(names, list):
            for item in names:
                if not isinstance(item, dict):
                    continue

                name = item.get("name")
                if name:
                    return str(name)

        return str(
            surah.get("name")
            or surah.get("title")
            or surah.get("arabic_name")
            or surah.get("name_ar")
            or ""
        )

    @staticmethod
    def _get_surah_period(surah: dict[str, Any]) -> str:
        location = (
            str(
                surah.get("location")
                or surah.get("period")
                or surah.get("revelation_place")
                or ""
            )
            .strip()
            .lower()
        )

        if location in {"makki", "meccan", "makkah", "macca"}:
            return "makki"

        if location in {"madani", "medinan", "madinah", "medina"}:
            return "madani"

        return "unknown"

    def _get_surah_icon(self, surah: dict[str, Any]) -> str:
        period = self._get_surah_period(surah)

        if period == "makki":
            return "🕋"

        if period == "madani":
            return "🕌"

        return ""

    @staticmethod
    def _get_surah_bismillah(surah: dict[str, Any]) -> dict[str, Any]:
        bismillah = surah.get("bismillah")

        if isinstance(bismillah, dict):
            return bismillah

        return {}

    @classmethod
    def _get_surah_bismillah_text(cls, surah: dict[str, Any]) -> str | None:
        text = str(cls._get_surah_bismillah(surah).get("text") or "").strip()
        return text or None

    @classmethod
    def _is_surah_bismillah_ayah(cls, surah: dict[str, Any]) -> bool:
        return bool(cls._get_surah_bismillah(surah).get("is_ayah", False))

    @classmethod
    def _should_show_bismillah_line(
        cls,
        surah: dict[str, Any],
        ayah_number: int,
    ) -> bool:
        if ayah_number != 1:
            return False

        bismillah_text = cls._get_surah_bismillah_text(surah)

        if not bismillah_text:
            return False

        return not cls._is_surah_bismillah_ayah(surah)

    @classmethod
    def _normalize_ayah_text(
        cls,
        surah: dict[str, Any],
        ayah_number: int,
        text: str,
    ) -> str:
        normalized_text = text.strip()

        if ayah_number != 1:
            return normalized_text

        if not cls._is_surah_bismillah_ayah(surah):
            return normalized_text

        bismillah_text = cls._get_surah_bismillah_text(surah)

        if not bismillah_text:
            return normalized_text

        if normalized_text == bismillah_text:
            return normalized_text

        if normalized_text.startswith(f"{bismillah_text} "):
            return normalized_text[len(bismillah_text) :].strip()

        return normalized_text

    def _build_ayah_from_item(self, ayah: dict[str, Any]) -> Ayah:
        metadata = self._get_ayah_metadata(ayah)
        surah_number = int(metadata.get("surah") or 0)
        ayah_number = int(metadata.get("ayah") or ayah.get("number") or 0)
        ayah_uuid = str(ayah.get("uuid") or ayah.get("id") or "")

        translation_item = self._cache.translation_map.get(ayah_uuid, {})
        translation = translation_item.get("text")
        surah = self._resolve_surah(metadata)
        bismillah_text = self._get_surah_bismillah_text(surah)
        show_bismillah_line = self._should_show_bismillah_line(
            surah,
            ayah_number,
        )

        return Ayah(
            text=self._normalize_ayah_text(
                surah,
                ayah_number,
                ayah.get("text", ""),
            ),
            uuid=ayah_uuid,
            translation=translation,
            surah_uuid=str(surah.get("uuid") or surah.get("id") or ""),
            surah_name=self._get_surah_name(surah),
            surah_number=surah_number,
            surah_period=self._get_surah_period(surah),
            surah_icon=self._get_surah_icon(surah),
            bismillah_text=bismillah_text,
            bismillah_is_ayah=self._is_surah_bismillah_ayah(surah),
            show_bismillah_line=show_bismillah_line,
            ayah_number=ayah_number,
            page=metadata.get("page"),
            juz=metadata.get("juz"),
        )

    async def random_ayah(self) -> Ayah:
        if not self._cache.ayahs:
            raise RuntimeError("Quran cache empty")

        ayah = random.choice(self._cache.ayahs)
        return self._build_ayah_from_item(ayah)

    async def next_ayah(self, current_uuid: str | None = None) -> Ayah:
        return await self._navigate_ayah(
            current_uuid=current_uuid,
            direction="next",
        )

    async def random_page(self) -> list[Ayah]:
        """Return all ayahs from a random Quran page."""
        if not self._cache.ayahs:
            raise RuntimeError("Quran cache empty")

        page_numbers = list(self._cache.page_ayahs)

        if not page_numbers:
            return []

        page_number = random.choice(page_numbers)
        return await self.get_ayahs_by_page(page_number)

    async def get_ayahs_by_page(self, page_number: int) -> list[Ayah]:
        """Get all ayahs for a specific page number."""
        if not self._cache.ayahs:
            raise RuntimeError("Quran cache empty")

        uuids = self._cache.page_ayahs.get(page_number)
        if not uuids:
            # Fall back to a scan in case the page index hasn't been built yet
            # (e.g. cache is still loading).
            return [
                self._build_ayah_from_item(ayah)
                for ayah in self._cache.ayahs
                if self._get_ayah_metadata(ayah).get("page") == page_number
            ]

        ayah_map = self._cache.ayah_map
        return [
            self._build_ayah_from_item(ayah_map[uuid])
            for uuid in uuids
            if uuid in ayah_map
        ]

    async def get_ayahs_by_first_ayah_uuid(self, ayah_uuid: str) -> list[Ayah]:
        """Get all ayahs for the page identified by the uuid of its first ayah."""
        if not self._cache.ayahs:
            raise RuntimeError("Quran cache empty")

        page = self._cache.uuid_page.get(ayah_uuid)

        if page is not None:
            return await self.get_ayahs_by_page(page)

        # Fall back to a scan if the index is incomplete.
        for ayah in self._cache.ayahs:
            if ayah.get("uuid") != ayah_uuid:
                continue

            page = self._get_ayah_metadata(ayah).get("page")

            if page is not None:
                return await self.get_ayahs_by_page(page)

            break

        return []

    async def _navigate_ayah(
        self,
        current_uuid: str | None = None,
        *,
        direction: str,
    ) -> Ayah:
        if not self._cache.ayahs:
            raise RuntimeError("Quran cache empty")

        if current_uuid is None:
            return await self.random_ayah()

        current_ayah = self._cache.ayah_map.get(current_uuid)
        if current_ayah is None:
            return await self.random_ayah()

        # Fast path: O(1) lookup using the prebuilt surah -> {ayah -> uuid} index.
        location = self._cache.uuid_surah_ayah.get(current_uuid)
        if location is not None:
            surah, number = location
            delta = 1 if direction == "next" else -1
            target_uuid = self._cache.surah_ayahs.get(surah, {}).get(number + delta)
            if target_uuid is not None:
                target = self._cache.ayah_map.get(target_uuid)
                if target is not None:
                    return self._build_ayah_from_item(target)

        # Fallback: sequential navigation through the ordered ayah list (used
        # when the index is incomplete, e.g. metadata was missing at load).
        current_index = next(
            (
                index
                for index, ayah in enumerate(self._cache.ayahs)
                if ayah.get("uuid") == current_uuid
            ),
            None,
        )

        if current_index is not None:
            delta = 1 if direction == "next" else -1
            next_index = (current_index + delta) % len(self._cache.ayahs)
            ayah = self._cache.ayahs[next_index]
            return self._build_ayah_from_item(ayah)

        return await self.random_ayah()
