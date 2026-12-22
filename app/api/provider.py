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

    async def _list_takhtit_uuids(self) -> list[str]:
        if self._takhtit_uuids is not None:
            return self._takhtit_uuids

        response = await self._get_with_retry("/takhtits/")
        data = response.json()

        uuids: list[str] = []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    u = item.get("id")
                    if isinstance(u, str) and u:
                        uuids.append(u)

        if not uuids:
            logger.warning("No takhtits found from /takhtits/")
        else:
            logger.info("Found %s takhtit uuids", len(uuids))

        self._takhtit_uuids = uuids
        return uuids

    async def list_ayahs(self) -> list[dict[str, Any]]:
        logger.info("Loading ayahs...")

        results: list[dict[str, Any]] = []
        offset = 0
        limit = 200

        while True:
            response = await self._get_with_retry(
                "/ayahs/",
                params={
                    "rasm_ol_mushaf": self._settings.QURAN_MUSHAF,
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
                    item_uuid = item.get("id")
                    if isinstance(item_uuid, str) and item_uuid:
                        if item_uuid in seen:
                            continue
                        seen.add(item_uuid)

                    results.append(item)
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

        results: list[dict[str, Any]] = []
        offset = 0
        limit = 200

        while True:
            response = await self._get_with_retry(
                "/surahs/",
                params={
                    "rasm_ol_mushaf": self._settings.QURAN_MUSHAF,
                    "offset": offset,
                    "limit": limit,
                },
            )
            surahs = self._extract_list(response.json())

            if not surahs:
                break

            results.extend(surahs)

            if len(surahs) < limit:
                break

            offset += len(surahs)

        logger.info("Loaded %s surahs", len(results))
        return results

    async def list_translations(self) -> list[dict[str, Any]]:
        try:
            response = await self._get_with_retry(
                "/translations/",
                params={
                    "language": self._settings.QURAN_TRANSLATION_LANGUAGE,
                    "rasm_ol_mushaf": self._settings.QURAN_MUSHAF,
                },
            )

            translations = self._extract_list(response.json())

            if not translations:
                logger.warning("No translations found")
                return []

            selected = None
            wanted = self._settings.QURAN_TRANSLATOR

            if wanted:
                for item in translations:
                    translator = item.get("translator", {})

                    if (
                        isinstance(translator, dict)
                        and translator.get("name") == wanted
                    ):
                        selected = item
                        break

            if selected is None:
                selected = translations[0]

            translation_uuid = selected.get("id")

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

                results.extend(items)

                if len(items) < limit:
                    break

                offset += len(items)

            logger.info("Finished loading %s translations", len(results))
            return results

        except httpx.HTTPError as exc:
            logger.warning("Translation loading failed: %s", exc)
            return []

    def _get_ayah_metadata(self, ayah: dict[str, Any]) -> dict[str, Any]:
        ayah_uuid = ayah.get("id")

        if ayah_uuid:
            metadata = self._cache.takhtit_map.get(ayah_uuid)
            if metadata:
                return metadata

        # Fall back to the position data embedded in the ayah itself
        # (breakers + surah object) so page lookups never go empty.
        return self._extract_ayah_breakers(ayah)

    @staticmethod
    def _extract_ayah_breakers(ayah: dict[str, Any]) -> dict[str, Any]:
        metadata: dict[str, Any] = {}

        number = ayah.get("number")
        if number is not None:
            metadata["ayah_number"] = number

        surah = ayah.get("surah")
        if isinstance(surah, dict):
            if surah.get("id"):
                metadata["surah_id"] = surah["id"]

            if surah.get("number") is not None:
                metadata["surah_number"] = surah["number"]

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
        surah_uuid = metadata.get("surah_id")

        if surah_uuid:
            surah = self._cache.surah_uuid_map.get(surah_uuid)
            if surah:
                return surah

        surah_number = metadata.get("surah_number")

        if surah_number is None:
            return {}

        return self._cache.surah_map.get(surah_number, {})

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
        surah_number = metadata.get("surah_number", 0)
        ayah_number = metadata.get("ayah_number", ayah.get("number", 0))
        ayah_uuid = ayah.get("id", "")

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
            surah_uuid=surah.get("id", ""),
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
            if ayah.get("id") != ayah_uuid:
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
                if ayah.get("id") == current_uuid
            ),
            None,
        )

        if current_index is not None:
            delta = 1 if direction == "next" else -1
            next_index = (current_index + delta) % len(self._cache.ayahs)
            ayah = self._cache.ayahs[next_index]
            return self._build_ayah_from_item(ayah)

        return await self.random_ayah()
