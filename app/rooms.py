"""In-memory room management for Golpoghor."""

import logging
import secrets
import string
import time
from dataclasses import dataclass, field
from typing import Optional

from fastapi import WebSocket

from app.config import ROOM_CODE_LENGTH, ROOM_EXPIRY_HOURS

log = logging.getLogger(__name__)
VOTE_TIMEOUT_SECONDS = 30
RECONNECT_GRACE_SECONDS = 120


@dataclass
class RoomState:
    """Current playback state for a room."""
    video_url: str = ""
    video_type: str = "url"  # "url" | "file"
    hls_url: str = ""  # Adaptive HLS stream (set after transcoding)
    is_playing: bool = False
    current_time: float = 0.0
    last_update: float = field(default_factory=time.time)
    playback_rate: float = 1.0
    screen_share_active: bool = False
    countdown_end: float = 0.0  # Unix timestamp when countdown finishes (0 = no countdown)
    subtitle_tracks: list[dict[str, str]] = field(default_factory=list)

    def set_playback(self, is_playing: bool, current_time: float) -> None:
        """Store an authoritative playback state update and stamp it with the server clock."""
        self.is_playing = is_playing
        self.current_time = current_time
        self.last_update = time.time()

    def authoritative_time(self) -> float:
        """Playback position right now, accounting for elapsed playback since the last update."""
        current = self.current_time
        if self.is_playing and self.video_url:
            current += max(0.0, time.time() - self.last_update) * self.playback_rate
        return current


@dataclass
class Room:
    code: str
    name: str
    is_private: bool = False
    created_at: float = field(default_factory=time.time)
    state: RoomState = field(default_factory=RoomState)
    connections: dict[str, WebSocket] = field(default_factory=dict)
    host_id: str = ""
    host_action_token: str = ""
    empty_since: float = 0.0
    user_names: dict[str, str] = field(default_factory=dict)
    user_pictures: dict[str, str] = field(default_factory=dict)  # user_id -> picture URL
    # Voting state
    voting_active: bool = False
    votes: dict[str, str] = field(default_factory=dict)  # voter_id -> candidate_id
    vote_start_time: float = 0.0

    @property
    def viewer_count(self) -> int:
        return len(self.connections)

    def is_expired(self) -> bool:
        return (time.time() - self.created_at) > (ROOM_EXPIRY_HOURS * 3600)

    def reconnect_grace_expired(self) -> bool:
        return bool(self.empty_since) and time.monotonic() - self.empty_since >= RECONNECT_GRACE_SECONDS


class RoomManager:
    """Manages all active rooms and their WebSocket connections."""

    def __init__(self):
        self._rooms: dict[str, Room] = {}

    def _generate_code(self) -> str:
        alphabet = string.ascii_uppercase + string.digits
        while True:
            code = "".join(secrets.choice(alphabet) for _ in range(ROOM_CODE_LENGTH))
            if code not in self._rooms:
                return code

    def create_room(self, name: str, video_url: str = "", video_type: str = "url", is_private: bool = False) -> Room:
        code = self._generate_code()
        state = RoomState(video_url=video_url, video_type=video_type)
        room = Room(code=code, name=name, is_private=is_private, state=state)
        self._rooms[code] = room
        return room

    def get_room(self, code: str) -> Optional[Room]:
        room = self._rooms.get(code.upper())
        if room and room.is_expired():
            log.info("room removed room=%s reason=age_expired", room.code)
            self.delete_room(code)
            return None
        if room and room.reconnect_grace_expired():
            log.info("room removed room=%s reason=reconnect_grace_expired", room.code)
            self.delete_room(code)
            return None
        return room

    def delete_room(self, code: str) -> None:
        self._rooms.pop(code.upper(), None)

    def list_rooms(self) -> list[dict]:
        self._cleanup_expired()
        return [
            {
                "code": r.code,
                "name": r.name,
                "viewers": r.viewer_count,
                "has_video": bool(r.state.video_url),
            }
            for r in self._rooms.values()
            if not r.is_private
        ]

    async def connect(self, code: str, user_id: str, websocket: WebSocket) -> Optional[Room]:
        room = self.get_room(code)
        if not room:
            return None
        await websocket.accept()
        room.connections[user_id] = websocket
        room.empty_since = 0.0
        return room

    def disconnect(self, code: str, user_id: str) -> bool:
        """Remove user from room. Returns True when the room becomes empty."""
        room = self._rooms.get(code.upper())
        if room:
            room.connections.pop(user_id, None)
            if room.viewer_count == 0:
                room.empty_since = time.monotonic()
                room.voting_active = False
                room.votes.clear()
                log.info("room empty room=%s reconnect_grace_seconds=%s", room.code, RECONNECT_GRACE_SECONDS)
                return True
        return False

    async def broadcast(self, code: str, message: dict, exclude_user: str = "") -> None:
        room = self.get_room(code)
        if not room:
            return
        dead = []
        for uid, ws in room.connections.items():
            if uid == exclude_user:
                continue
            try:
                await ws.send_json(message)
            except Exception as error:
                log.warning("websocket send failed room=%s user=%s error=%s", code, uid, error)
                dead.append(uid)
        for uid in dead:
            room.connections.pop(uid, None)

    def _cleanup_expired(self) -> None:
        for code, room in list(self._rooms.items()):
            if room.is_expired() or room.reconnect_grace_expired():
                reason = "age_expired" if room.is_expired() else "reconnect_grace_expired"
                log.info("room removed room=%s reason=%s", room.code, reason)
                del self._rooms[code]


room_manager = RoomManager()
