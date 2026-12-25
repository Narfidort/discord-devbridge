"""Minimal, resilient Discord REST API client (no discord.py bloat)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx

from .common import log

API_BASE = "https://discord.com/api/v10"
MAX_MSG_LEN = 1900  # Leave headroom under Discord's 2000-char hard limit


def chunk_message(text: str, limit: int = MAX_MSG_LEN) -> list[str]:
    """Split long markdown text cleanly into <= limit chunks, keeping fenced code blocks intact."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    open_fence: str | None = None

    while remaining:
        prefix = f"{open_fence}\n" if open_fence else ""
        avail = limit - len(prefix) - 10  # reserve space for closing fence if needed
        if len(remaining) <= avail:
            chunks.append(prefix + remaining)
            break

        # Prefer splitting at double newline, then single newline, then space
        cut = remaining.rfind("\n\n", 0, avail)
        if cut < avail // 3:
            cut = remaining.rfind("\n", 0, avail)
        if cut < avail // 3:
            cut = remaining.rfind(" ", 0, avail)
        if cut <= 0:
            cut = avail

        part = remaining[:cut].rstrip()
        remaining = remaining[cut:].lstrip("\n")

        # Track markdown code fence state across chunks
        cur_fence = open_fence
        for line in part.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                if cur_fence is None:
                    cur_fence = stripped
                else:
                    cur_fence = None

        chunk = prefix + part
        if cur_fence is not None:
            chunk += "\n```"
        chunks.append(chunk)
        open_fence = cur_fence

    return chunks


class DiscordClient:
    def __init__(self, token: str, timeout: float = 30.0) -> None:
        self.token = token
        self._client = httpx.Client(
            base_url=API_BASE,
            headers={
                "Authorization": f"Bot {token}",
                "User-Agent": "NvDevBridge/1.0",
            },
            timeout=timeout,
        )

    def close(self) -> None:
        self._client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        for attempt in range(5):
            try:
                resp = self._client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                if attempt == 4:
                    raise
                log(f"Discord HTTP error ({method} {path}): {exc}; retrying...")
                time.sleep(2.0 * (attempt + 1))
                continue

            if resp.status_code == 429:
                retry_after = 2.0
                try:
                    retry_after = float(resp.json().get("retry_after", 2.0))
                except Exception:
                    pass
                time.sleep(min(retry_after + 0.3, 15.0))
                continue

            if resp.status_code >= 500 and attempt < 4:
                time.sleep(2.0 * (attempt + 1))
                continue

            resp.raise_for_status()
            if resp.status_code == 204 or not resp.content:
                return None
            return resp.json()
        raise RuntimeError(f"Discord request failed after retries: {method} {path}")

    def get_me(self) -> dict[str, Any]:
        return self._request("GET", "/users/@me")

    def get_channel(self, channel_id: str) -> dict[str, Any]:
        return self._request("GET", f"/channels/{channel_id}")

    def list_guild_channels(self, guild_id: str) -> list[dict[str, Any]]:
        data = self._request("GET", f"/guilds/{guild_id}/channels")
        return data if isinstance(data, list) else []

    def create_guild_channel(self, guild_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/guilds/{guild_id}/channels", json=payload)

    def modify_channel(self, channel_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/channels/{channel_id}", json=payload)

    def get_message(self, channel_id: str, message_id: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/channels/{channel_id}/messages/{message_id}")
        except Exception:
            return None

    def pin_message(self, channel_id: str, message_id: str) -> None:
        try:
            self._request("PUT", f"/channels/{channel_id}/pins/{message_id}")
        except Exception:
            pass

    def create_thread(
        self,
        channel_id: str,
        name: str,
        auto_archive_duration: int = 10080,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": name[:100],
            "auto_archive_duration": auto_archive_duration,
        }
        if message_id:
            return self._request(
                "POST",
                f"/channels/{channel_id}/messages/{message_id}/threads",
                json=payload,
            )
        payload["type"] = 11  # PUBLIC_THREAD
        return self._request("POST", f"/channels/{channel_id}/threads", json=payload)

    def archive_thread(self, thread_id: str) -> dict[str, Any]:
        return self._request("PATCH", f"/channels/{thread_id}", json={"archived": True})

    def get_messages(
        self, channel_id: str, after: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if after:
            params["after"] = after
        data = self._request("GET", f"/channels/{channel_id}/messages", params=params)
        # Discord returns newest-first; sort oldest-first by snowflake int
        return sorted(data, key=lambda m: int(m["id"]))

    def get_active_threads(
        self, guild_id: str, parent_ids: str | set[str] | list[str]
    ) -> list[dict[str, Any]]:
        data = self._request("GET", f"/guilds/{guild_id}/threads/active")
        threads = data.get("threads", []) if isinstance(data, dict) else []
        allowed = {parent_ids} if isinstance(parent_ids, str) else {str(p) for p in parent_ids}
        return [
            t
            for t in threads
            if str(t.get("parent_id", "")) in allowed
            and not (t.get("thread_metadata") or {}).get("archived")
        ]

    def trigger_typing(self, channel_id: str) -> None:
        try:
            self._request("POST", f"/channels/{channel_id}/typing")
        except Exception:
            pass

    def send_message(
        self,
        channel_id: str,
        content: str,
        files: list[Path] | None = None,
    ) -> list[dict[str, Any]]:
        chunks = chunk_message(content) if content else []
        valid_files = [p for p in (files or []) if p.exists() and p.is_file()]
        sent: list[dict[str, Any]] = []

        if not chunks and valid_files:
            chunks = [""]

        for idx, chunk in enumerate(chunks):
            is_last = idx == len(chunks) - 1
            if is_last and valid_files:
                multipart_files = []
                opened = []
                try:
                    for f_idx, fpath in enumerate(valid_files[:10]):
                        fh = open(fpath, "rb")
                        opened.append(fh)
                        multipart_files.append((f"files[{f_idx}]", (fpath.name, fh)))
                    payload = {"content": chunk}
                    msg = self._request(
                        "POST",
                        f"/channels/{channel_id}/messages",
                        data={"payload_json": json.dumps(payload, ensure_ascii=False)},
                        files=multipart_files,
                    )
                    if msg:
                        sent.append(msg)
                finally:
                    for fh in opened:
                        fh.close()
            else:
                msg = self._request(
                    "POST",
                    f"/channels/{channel_id}/messages",
                    json={"content": chunk},
                )
                if msg:
                    sent.append(msg)
        return sent

    def edit_message(self, channel_id: str, message_id: str, content: str) -> dict[str, Any] | None:
        clipped = content[:1950]
        return self._request(
            "PATCH",
            f"/channels/{channel_id}/messages/{message_id}",
            json={"content": clipped},
        )

    def delete_message(self, channel_id: str, message_id: str) -> bool:
        """Delete a message (used to clean up progress cards / obsolete dashboard posts)."""
        try:
            self._request("DELETE", f"/channels/{channel_id}/messages/{message_id}")
            return True
        except Exception:
            return False

    def download_attachment(self, url: str, dest: Path, max_bytes: int = 20 * 1024 * 1024) -> Path | None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with httpx.stream("GET", url, timeout=30.0, follow_redirects=True) as r:
                r.raise_for_status()
                total = 0
                with open(dest, "wb") as f:
                    for chunk in r.iter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            return None
                        f.write(chunk)
            return dest
        except Exception as exc:
            log(f"Attachment download failed ({url}): {exc}")
            return None
