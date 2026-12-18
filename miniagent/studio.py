"""Studio service: groups, running tasks and the requester's side of the chat.

A room's ordinary conversation is read-only. The addressed member interprets
each message using that room's history, current task and published deliveries.
Explicit work and changes reach TeamTask through the same service as CLI dispatch.
"""

from __future__ import annotations

import io
import json
import logging
import re
import threading
import uuid
import zipfile
from collections import deque
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from .plan_view import plan_view
from .config import Settings, fast_profile
from .providers import DeepSeekProvider, Provider
from .store import Group, GroupStore, Store, Member, now
from .roles import Roles
from .attachments import Uploads
from .assistant_room import workspace_evidence, progress, read_dispatch, legacy_dispatch_origins
from . import checkpoint, dispatch_notices, recovery, studio_dispatch, studio_admin, studio_cleanup
from .studio_tools import assistant_tools, update_settings
from .folders import bind, sync
from .evaluation import validate, evaluate, snapshot, task_changes
from .provider_http import ProviderError
from .room_workspace import RoomWorkspace
from .room_turn import decide, read_excerpt, room_evidence
from .team import HumanChannel, TeamTask

ProviderFactory = Callable[[Settings], Provider]


def deepseek_factory(settings: Settings) -> Provider:
    return DeepSeekProvider(api_key=settings.api_key, base_url=settings.base_url, model=settings.model,
                            thinking=settings.thinking, reasoning_effort=settings.reasoning_effort,
                            max_output_tokens=settings.max_output_tokens, timeout=settings.request_timeout_seconds,
                            deadline_seconds=settings.request_deadline_seconds, max_retries=settings.max_retries)


class StudioError(RuntimeError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Running:
    task_id: str
    primary: str
    channel: HumanChannel
    cancel: threading.Event
    control: checkpoint.Continuation = field(default_factory=checkpoint.Continuation)
    thread: threading.Thread | None = None
    activity: deque = field(default_factory=lambda: deque(maxlen=3000))
    activity_seq: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    meter: Any = None


def mention(text: str, store: GroupStore) -> tuple[str | None, str]:
    """``@id`` (or ``@Name``) at the very start addresses one member."""
    message = text.lstrip()
    if not message.startswith("@"):
        return None, text
    aliases = sorted(((alias, member.id) for member in store.group.members
                      for alias in (member.id, member.name)), key=lambda pair: -len(pair[0]))
    for alias, identity in aliases:
        match = re.match(r"@" + re.escape(alias) + r"(?=$|[\s,:：，])[\s,:：，]*", message, re.IGNORECASE)
        if match:
            return identity, message[match.end():].strip() or text
    raise StudioError(f"{message.split()[0]} is not a member of this group.")


def steer_addresses(text, store):
    recipients = []
    rest = text
    while rest.lstrip().startswith("@"):
        identity, body = mention(rest, store)
        if identity not in recipients:
            recipients.append(identity)
        if body == rest:
            break
        rest = body
    return recipients



@dataclass(frozen=True)
class ObservedTask:
    group_id: str
    run: Running
    question: dict | None


class Studio:
    def __init__(self, settings: Settings, provider_factory: ProviderFactory | None = None) -> None:
        self.settings = settings
        self.env_file = Path('.env').resolve()
        self.roles = Roles(settings.runs_dir)
        self.uploads = Uploads(settings.runs_dir)
        self._closed = False
        self._active_requests = 0
        self.update_pending = False
        self.store = Store(settings.runs_dir)
        self.provider_factory = provider_factory or deepseek_factory
        self._running: dict[str, Running] = {}
        self._lock = threading.RLock()
        self._dispatch_changed = threading.Condition(self._lock)
        self._folder_sync_lock = threading.Lock()

    # -- groups -----------------------------------------------------------
    def create_group(self, name: str, members: list[dict], lead: str, mode: str = "interactive", *, role_ids=(), kind="group", created_by=None) -> dict:
        try:
            if not isinstance(role_ids, (list, tuple)) or len(set(role_ids)) != len(role_ids):
                raise ValueError("Invalid library roles")
            with self._lock:
                selected = [self.roles.get(r) for r in role_ids]
                notes = {m["id"]:m.get("note","") for m in members}
                roster = [m for m in members if m["id"] not in role_ids]
                roster.extend({**row,"note":notes.get(row["id"],"")} for row in selected)
                source = self.group(created_by["group_id"]).group if created_by else None
                from_assistant = source is not None and source.kind == "assistant"
                store = self.store.create(name, roster, lead, mode, role_ids=list(role_ids), kind=kind,
                                          created_by=created_by, pinned=from_assistant and kind=="group",
                                          folder=source.folder if from_assistant else "")
                self._bind_matching_roles(store.group)
                self.store.update_group(store)
                dispatch_notices.group_created(self, store)
        except (ValueError, KeyError) as exc:
            raise StudioError(str(exc)) from None
        return self.summary(store)

    def _bind_matching_roles(self, group):
        if group.kind == "assistant":
            return
        existing = {row["id"]: row for row in self.roles.list()}
        for member in group.members:
            if member.id in group.role_ids:
                continue
            row = existing.get(member.id)
            if row is None:
                self.roles.save(member.__dict__)
            elif (member.name, member.prompt) != (row["name"], row["prompt"]):
                continue  # A different local role may share a short ID.
            group.role_ids.append(member.id)

    def summary(self, store: GroupStore) -> dict:
        running = self._running.get(store.group.id)
        tasks = store.tasks()
        return {**store.group.to_dict(), "workspace_path":store.group.folder or str(store.project.root.resolve()),
                "team_id":store.team.id, "team_name":store.team.name,
                "session_name":store.group.name if store.parent else "默认会话",
                "archived":store.group.archived or store.team.archived, "running": bool(running),
                "paused_task_id":next((r["id"] for r in tasks if r["status"]=="paused"), None),
                "interrupted_task_id":tasks[-1]["id"] if tasks and not running and recovery.eligible(store, tasks[-1]) else None,
                "waiting_for_you": bool(running and running.channel.pending()),
                "last_activity": (store.root/"chat.jsonl").stat().st_mtime, "tasks": len(tasks), "last_status": tasks[-1]["status"] if tasks else None}

    def groups(self) -> list[dict]:
        return [self.summary(self.store.get(g.id)) for g in self.store.groups()]

    def sessions(self, group_id):
        with self._lock:
            room = self.group(group_id)
            return [self.summary(item) for item in self.store.sessions(room.parent or room)]

    def create_session(self, group_id, name):
        with self._lock:
            room = self.group(group_id)
            owner = room.parent or room
            self._require_available(owner)
            if owner.group.kind != "group" or not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
                raise StudioError("请选择群组，并填写 1 至 120 个字符的会话名称。")
            return self.summary(self.store.create_session(owner, name))

    def conversations(self):
        return [self.summary(self.group(g.id)) for g in self.store.conversations()]

    def group(self, group_id: str) -> GroupStore:
        try:
            return self.store.get(group_id)
        except KeyError:
            raise StudioError("Unknown group.", 404) from None

    def update_group(self, group_id: str, changes: dict) -> dict:
        store = self.group(group_id)
        with self._lock:
            if store.parent and changes.keys() & {"members", "lead", "role_ids", "mode", "pinned"}:
                shared = {k:v for k,v in changes.items() if k in {"members","lead","role_ids","mode","pinned"}}
                if len(shared) != len(changes):
                    raise StudioError("请分别更新群组设置和会话设置。")
                self.update_group(store.team.id, shared)
                return self.summary(store)
            if not store.parent and changes.get("archived") and any(
                    room.group.id in self._running for room in self.store.sessions(store)):
                raise StudioError("群组中仍有会话正在执行任务。", 409)
            if "folder" in changes and any(t["status"]=="paused" for t in store.tasks()):
                raise StudioError("请先完成或结束暂停的任务，再更换这个会话的工作区。",409)
            if group_id in self._running and ("folder" in changes or changes.get("archived")):
                raise StudioError("Wait for the task before rebinding or archiving its workspace.", 409)
            group = store.group
            original = group.to_dict()
            old_project, old_state = store.project, store.folder_state
            try:
                if "name" in changes:
                    group.name = str(changes["name"]).strip()
                if "mode" in changes:
                    group.mode = changes["mode"]
                if "members" in changes:
                    group.members = [Member(id=m["id"].strip(), name=(m.get("name") or m["id"]).strip(),
                                            prompt=(m.get("prompt") or "").strip(), note=m.get("note", "")) for m in changes["members"]]
                for key in ("archived","pinned"):
                    if key in changes:
                        if type(changes[key]) is not bool:
                            raise ValueError("Expected a boolean")
                        setattr(group,key,changes[key])
                if "role_ids" in changes:
                    group.role_ids = list(changes["role_ids"])
                    members = {m.id:m for m in group.members}
                    for key in group.role_ids:
                        row = self.roles.get(key)
                        members[key] = Member(key,row["name"],row["prompt"], members[key].note if key in members else "")
                    group.members = list(members.values())
                group.role_ids = [r for r in group.role_ids if r in {m.id for m in group.members}]
                if "folder" in changes:
                    if changes["folder"]:
                        bind(store, changes["folder"])
                        path = Path(group.folder)
                        for other in self.store.sessions(store.parent or store):
                            if other is store or not other.group.folder:
                                continue
                            sibling = Path(other.group.folder)
                            if path.is_relative_to(sibling) or sibling.is_relative_to(path):
                                raise ValueError("该目录与同群其他会话的工作区重叠，请选择独立目录。")
                    else:
                        group.folder = ""
                if "lead" in changes:
                    group.lead = changes["lead"]
                group.validate()
                if "members" in changes or "role_ids" in changes:
                    self._bind_matching_roles(group)
                if group.folder != original["folder"]:
                    store.select_project()
                self.store.update_group(store)
            except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
                restored = type(group).from_dict(original)
                store.group.__dict__.update(restored.__dict__)
                store.project, store.folder_state = old_project, old_state
                raise StudioError(f"Invalid change: {exc}") from None
            old_names = {m["id"]:m["name"] for m in original["members"]}
            new_names = {m.id:m.name for m in group.members}
            store.append("group_updated", name=group.name, mode=group.mode, lead=group.lead,
                         members=[m.__dict__ for m in group.members],
                         joined=[name for rid,name in new_names.items() if rid not in old_names],
                         left=[name for rid,name in old_names.items() if rid not in new_names])
        return self.summary(store)

    def change_members(self, group_id, add_role_ids=(), remove_member_ids=(), lead=None):
        """Apply a membership delta against the current roster under the same lock as UI edits."""
        with self._lock:
            store = self.group(group_id)
            store = store.parent or store
            group_id = store.group.id
            self._require_available(store)
            group = store.group
            if group.kind != "group":
                raise StudioError("Choose an existing group chat for membership changes.")
            for ids in (add_role_ids, remove_member_ids):
                if not isinstance(ids, (list, tuple)) or not all(isinstance(i, str) and i for i in ids):
                    raise StudioError("Member IDs must be a list of role IDs.")
            if not add_role_ids and not remove_member_ids and lead is None:
                raise StudioError("Specify members to add or remove, or a new lead.")
            add, remove = set(add_role_ids), set(remove_member_ids)
            if add & remove:
                raise StudioError("A member cannot be added and removed in the same change.")
            members = {m.id:m for m in group.members if m.id not in remove}
            bound = [rid for rid in group.role_ids if rid not in remove]
            for rid in dict.fromkeys(add_role_ids):
                role = self.roles.get(rid)
                local = members.get(rid)
                if local and rid not in bound and (local.name, local.prompt) != (role["name"], role["prompt"]):
                    raise StudioError(f"A different local member already uses {rid}.")
                if not local:
                    members[rid] = Member(rid, role["name"], role["prompt"])
                if rid not in bound:
                    bound.append(rid)
            next_lead = group.lead if lead is None else lead
            if next_lead not in members:
                raise StudioError("Specify a remaining member as lead when removing the current lead.")
            if (list(members) == [m.id for m in group.members] and bound == group.role_ids and next_lead == group.lead):
                return self.summary(store)
            return self.update_group(group_id, {"members":[m.__dict__ for m in members.values()],
                                                "role_ids":bound, "lead":next_lead})

    # -- messages ---------------------------------------------------------
    def post(self, group_id, text, *, attachments=(), options=None, queue=False, dispatched_by=None, client_id=None, urgent=False):
        store = self.group(group_id)
        if not isinstance(text, str) or len(text) > 60_000:
            raise StudioError("Expected a message of at most 60000 characters")
        if not isinstance(attachments, (list, tuple)) or len(attachments) > 20:
            raise StudioError("Expected up to 20 attachments")
        if type(urgent) is not bool:
            raise StudioError("urgent must be a boolean")
        if client_id is not None and (not isinstance(client_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", client_id)):
            raise StudioError("Invalid client message ID")
        receipt = {"client_id":client_id} if client_id else {}
        refs = [self.uploads.room_ref(store, ref) for ref in attachments]
        if not text.strip() and not refs:
            raise StudioError("The message is empty.")
        if self.settings.api_key and self.settings.api_key in text:
            raise StudioError("Message contains the configured API key.")
        options = {} if options is None else options
        settings, mode = self._task_settings(store, options)
        with store.turn_lock, ExitStack() as turn_scope:
            if client_id and (previous := store.client_message(client_id)):
                if previous["text"] != text or previous.get("attachments", []) != refs:
                    raise StudioError("Message ID already used for different content", 409)
                return {"route":"received", "seq":previous["seq"], "task_id":previous.get("task_id")}
            with self._lock:
                self._require_available(store)
                current = self._running.get(group_id)
                assistant = store.group.kind == "assistant"
                target, body = (None, text) if assistant else mention(text, store)
                question = current.channel.pending() if current else None
                member_ids = {m.id for m in store.group.members}
                actor = target or (question["agent"] if question and question["agent"] in member_ids else store.group.lead)
            if queue:
                return self._submit(store, text, body, target or store.group.lead, refs, options, settings, mode,
                                    dispatched_by=dispatched_by, receipt=receipt)
            if assistant:
                # The assistant answers, looks things up and acts in one agent loop (assistant.py).
                from .assistant import AssistantTurn
                stream = turn_scope.enter_context(store.previews.room_turn(actor, text, refs, client_id=client_id))
                return AssistantTurn(self, store, text, refs, settings, stream, receipt).run()

            stream = turn_scope.enter_context(store.previews.room_turn(actor, text, refs, client_id=client_id))
            active = {"id":current.task_id, "primary":current.primary, "mailboxes":current.channel.enabled,
                      "interrupts":current.channel.interrupts} if current else None
            workspace = RoomWorkspace(store, settings.api_key)
            context = room_evidence(store, actor, active, question, refs, self.roles)
            context["workspace"] = workspace.describe()
            # Keep the identity of each observed execution and question until the model returns.
            recipients = {current.task_id:ObservedTask(group_id,current,question)} if current else {}
            children = {}
            owner_names = {}
            lookups = []
            try:
                def read(args):
                    if "workspace_path" in args:
                        if set(args) - {"workspace_path", "offset"}:
                            return "Reference a single file source."
                        result = workspace.inspect(args["workspace_path"], args.get("offset", 0))
                        return json.dumps(result, ensure_ascii=False)
                    child = children.get(args.get("task_id")) if isinstance(args.get("task_id"), str) else None
                    if child:
                        excerpt = read_dispatch(self, child, args)
                    else:
                        excerpt = read_excerpt(store, self.uploads, context, args)
                    return excerpt.replace(settings.api_key, "[redacted]") if settings.api_key else excerpt
                turn = decide(self.provider_factory(settings), context, text, read, on_stream=stream)
            except (ProviderError, ValueError) as exc:
                raise StudioError(f"无法处理会话消息：{exc}", 503) from None

            with self._lock:
                self._require_available(store)
                if lookups:
                    receipt = {**receipt, "routing_lookups":lookups}
                metadata = {"requested_tools":list(turn.requested_tools)} if turn.requested_tools else {}
                if turn.action == "start_room_task":
                    return self._submit(store, text, body, target or store.group.lead, refs, options, settings, mode,
                                        receipt=receipt, initial_calls=(turn.arguments or {}).get("initial_calls"))
                if turn.action in ("pause_room_task", "resume_room_task"):
                    if turn.action == "resume_room_task" and turn.task_id == context.get("interrupted_task"):
                        return self._recover(store, turn.task_id, text, refs, receipt, options)
                    operation = self.pause_task if turn.action == "pause_room_task" else self.resume_task
                    try:
                        info = operation(turn.task_id)
                        answer = "已请求暂停，将在保存断点后停下。" if turn.action == "pause_room_task" else f"已继续任务 {info['task_id']}。"
                    except StudioError as exc:
                        answer = str(exc)
                elif turn.action == "reply":
                    answer = turn.text
                else:
                    tid = turn.task_id or (current.task_id if current else None)
                    args = turn.arguments or {}
                    to = (steer_addresses(text, store) if target and turn.action == "change_current_task"
                          and current and current.channel.enabled else args.get("recipients"))
                    route = self._deliver_turn(store, recipients.get(tid), turn.action, text, refs, {} if tid in owner_names else receipt,
                                               recipients=to, urgent=urgent or args.get("urgent", False))
                    if route != "stale":
                        if tid in owner_names:
                            verb = "答复" if route == "answer" else "修改要求"
                            self._record_reply(store, actor, text, refs,
                                               f"已将{verb}转交给「{owner_names[tid]}」的任务 {tid}。", receipt)
                        return {"route":route, "task_id":tid}
                    answer = "刚才的问题或执行已经结束。这条消息没有转交给其他任务。"
                if settings.api_key:
                    answer = answer.replace(settings.api_key, "[redacted]")
                return self._record_reply(store, actor, text, refs, answer, receipt, issue=turn.issue, metadata=metadata)

    @staticmethod
    def _record_reply(store, actor, text, refs, answer, receipt, *, issue=None, metadata=None):
        message = store.append("user_message", text=text, addressed=actor, attachments=refs, **receipt)
        store.append("room_reply", text=answer, agent=actor, in_reply_to=message["seq"], **(metadata or {}), **({"routing_issue":issue} if issue else {}))
        return {"route":"reply", "text":answer}

    def _deliver_turn(self, source, observed, action, text, refs, receipt, *, recipients=None, urgent=False):
        if not observed or self._running.get(observed.group_id) is not observed.run or observed.run.control.requested.is_set():
            return "stale"
        answering = action == "answer_open_question"
        if answering and not observed.question:
            return "stale"
        if refs and source.group.id != observed.group_id:
            target = self.group(observed.group_id)
            refs = [self.uploads.forward(source, target, ref, self.settings.api_key) for ref in refs]
        # receive also checks cancellation, completion and the exact pending question under its lock.
        if recipients and any(not isinstance(agent, str) or agent not in observed.run.channel.names for agent in recipients):
            raise StudioError("Unknown recipient for this running task")
        return observed.run.channel.receive(text, attachments=refs, steer_only=not answering,
                                            recipients=recipients, urgent=urgent and observed.run.channel.interrupts,
                                            answer_to=observed.question["id"] if answering else None, client_id=receipt.get("client_id"))

    def _require_available(self, store):
        if (store.root/".pending-artifact-delete.json").exists() or (store.root/".resetting-default").exists():
            raise StudioError("该会话有待完成的清理操作，请通过工作室助手重试。",409)
        if self._closed or store.group.archived or store.team.archived or not store.root.is_dir():
            raise StudioError("Conversation unavailable", 409)

    def _submit(self, store, text, body, primary, refs, options, settings, mode, *, dispatched_by=None, receipt=None, redispatched_from=None, initial_calls=None, continued_from=None):
        group_id = store.group.id
        with self._lock:
            self._require_available(store)
            store.group.member(primary)
            queued = group_id in self._running or any(t["status"]=="paused" for t in store.tasks())
            pinned = "thinking" in options  # chosen by the requester or the assistant, not filled in below
            options = {**options, "thinking":settings.thinking, "interaction_mode":mode,
                       "member_max_steps":settings.limits.max_steps, "lead_max_steps":settings.team.lead_max_steps,
                       "max_delegations":settings.team.max_delegations}
            tid = "t-" + uuid.uuid4().hex[:12]
            receipt = receipt or {}
            if queued:
                event = store.append("queued_message", task_id=tid, text=text, attachments=refs, **receipt)
            else:
                event = store.append("user_message", task_id=tid, text=text, attachments=refs, addressed=primary, **receipt)
            record = {"id":tid, "group_id":group_id, "room_kind":store.group.kind, "status":"queued", "created_at":now(), "primary":primary,
                      "text":body, "trigger_seq":event["seq"], "options":options, "active":[]}
            if pinned:
                record["thinking_pinned"] = True
            if continued_from:
                record["continued_from"] = continued_from
            if initial_calls:
                record["initial_calls"] = initial_calls
            if redispatched_from:
                record["redispatched_from"] = redispatched_from
            if dispatched_by:
                record["dispatched_by"] = dispatched_by
            if queued:
                record["queued_message"] = {"text":text,"attachments":refs,"addressed":primary}
            store.save_task(record)
            dispatch_notices.task_receipt(self, store, record)
            if queued:
                return {"route":"queued","task_id":tid}
            self._start(store, record)
            return {"route":"task", "task_id":tid}

    def _task_settings(self, store, options):
        if not isinstance(options, dict) or options.keys() - {
                "thinking","interaction_mode","member_max_steps","lead_max_steps","max_delegations","checks",
                "budget_minutes","budget_tokens","mode","reasoning_effort",
                "reviewer_model","reviewer_thinking"}:
            raise StudioError("Invalid task options")
        if options.get("mode", "standard") not in ("standard", "fast"):
            raise StudioError("mode must be standard or fast")
        if options.get("reasoning_effort", "high") not in ("low", "high", "max"):
            raise StudioError("reasoning_effort must be low, high or max")
        mode = options.get("interaction_mode", store.group.mode)
        if mode not in ("interactive","autonomous"):
            raise StudioError("Unknown interaction mode")
        validate(options.get("checks", []))
        for key, top in (("budget_minutes", 24 * 60), ("budget_tokens", 1_000_000_000)):
            value = options.get(key, 0)
            if type(value) not in (int, float) or not 0 <= value <= top:
                raise StudioError(f"{key} must be a number from 0 to {top}")
        base = self.settings
        settings = replace(base, thinking=options.get("thinking", base.thinking),
                           reasoning_effort=options.get("reasoning_effort", base.reasoning_effort),
                           reviewer_model=options.get("reviewer_model", base.reviewer_model),
                           reviewer_thinking=options.get("reviewer_thinking", base.reviewer_thinking),
                           limits=replace(base.limits, max_steps=options.get("member_max_steps", base.limits.max_steps)),
                           team=replace(base.team, **{k:options[k] for k in ("max_delegations","lead_max_steps") if k in options}))
        if options.get("mode") == "fast":
            settings = fast_profile(settings)
            if "reasoning_effort" in options:  # the requester's explicit effort wins over fast mode's low
                settings = replace(settings, reasoning_effort=options["reasoning_effort"])
        return settings, mode

    def _start(self, store, record, saved=None):
        tid, primary = record["id"], record["primary"]
        try:
            settings, mode = self._task_settings(store, record["options"])
            provider = self.provider_factory(settings)
            reviewer_provider = self.provider_factory(settings.reviewer()) if settings.distinct_reviewer else None
            member_provider = self.provider_factory(settings.member()) if settings.team.fast else None
            if saved:
                group = Group.from_dict(saved["team"])
            else:
                previous = next((r for r in reversed(store.tasks()) if r["id"] != tid and r["status"] != "queued"), None)
                if previous and recovery.eligible(store, previous):
                    recovery.preserve_drafts(store, previous, recovery.handoff(store, previous))
                with self._folder_sync_lock:
                    warnings = sync(store, importing=True, key=settings.api_key)
                for warning in warnings:
                    store.append("system",task_id=tid,text=warning)
                members = []
                for member in store.group.members:
                    if member.id in store.group.role_ids:
                        role = self.roles.get(member.id)
                        member = Member(role["id"],role["name"],role["prompt"],member.note)
                    if member.note:
                        member = replace(member,prompt=member.prompt+"\nGroup note: "+member.note)
                    members.append(member)
                group = replace(store.group, members=members, role_ids=list(store.group.role_ids), mode=mode)
            if "queued_message" in record:
                event = next((e for e in store.chat() if e["kind"] == "user_message" and e.get("task_id") == tid), None)
                if event is None:
                    event = store.append("user_message", task_id=tid, **record["queued_message"])
                record["trigger_seq"] = event["seq"]
                del record["queued_message"]
                store.save_task(record)
            cancel = threading.Event()
            running = Running(tid, primary, HumanChannel(store, tid, cancel.is_set), cancel)
            task = TeamTask(store, provider, settings, task_id=tid, text=record["text"], primary=primary,
                            trigger_seq=record["trigger_seq"], channel=running.channel, should_cancel=cancel.is_set,
                            on_activity=lambda e: self._activity(running, e))
            task.continued_from = record.get("continued_from")
            task.initial_calls = record.get("initial_calls", [])
            task.group = group
            running.channel.names = {m.id:m.name for m in group.members}
            task.control = running.control = checkpoint.Continuation(saved)
            running.channel.control = task.control
            if saved:
                running.channel.restore(saved["channel"])
            task.dispatched_by = record.get("dispatched_by")
            task.interactive = mode == "interactive"
            task.studio = self
            running.meter = task.meter
            task.redispatched_from = record.get("redispatched_from")
            task.reviewer_provider = reviewer_provider
            task.member_provider = member_provider
            task.provider_factory = self.provider_factory
            task.thinking_pinned = bool(record.get("thinking_pinned"))
            task.effort_pinned = "reasoning_effort" in (record.get("options") or {})  # only set when chosen
            task.options = record["options"]
            task.created_at = record["created_at"]
            running.thread = threading.Thread(target=self._run, args=(store.group.id, task, running),
                                              name=f"task-{tid}", daemon=True)
            if saved:
                record["status"] = "running"
                store.save_task(record)
                checkpoint.path_for(store,tid).unlink()
                store.append("task_resumed",task_id=tid,agent=primary)
            self._running[store.group.id] = running
            running.thread.start()
        except Exception as exc:
            self._running.pop(store.group.id, None)
            if saved:
                checkpoint.save(checkpoint.path_for(store,tid),saved)
                record.update(status="paused",error=str(exc))
                store.save_task(record)
                raise StudioError(str(exc),503) from None
            record.update(status="failed", finished_at=now(), error=str(exc))
            store.save_task(record)
            store.append("task_finished", task_id=tid, status="failed", error=str(exc))
            dispatch_notices.task_outcome(self, store, record)
            self._dispatch_changed.notify_all()
            raise StudioError(str(exc), 503) from None

    def _advance(self, store):
        if self._closed or store.group.archived or store.team.archived or store.group.id in self._running:
            return
        records = store.tasks()
        if any(r["status"]=="paused" for r in records):
            return
        for record in records:
            if record.get("status") == "queued":
                try:
                    self._start(store, record)
                    break
                except StudioError:
                    continue

    def restore_queue(self):
        with self._lock:
            groups = self.store.conversations()
            unavailable = set()
            for group in groups:
                try:
                    studio_admin.recover(self,self.group(group.id))
                except (OSError, ValueError) as exc:
                    unavailable.add(group.id)
                    logging.getLogger(__name__).warning("Pending cleanup for %s: %s",group.id,exc)
            legacy = {}
            assistant_ids = {group.id for group in groups if group.kind == "assistant"}
            for gid in assistant_ids:
                legacy.update(legacy_dispatch_origins(self.group(gid)))
            for g in groups:
                if g.id in unavailable:
                    continue
                store = self.group(g.id)
                # Older releases wrote pinned=False for every room. An update in those
                # releases did not record which preferences were changed, so respect it.
                if (g.kind == "group" and (g.created_by or {}).get("group_id") in assistant_ids
                        and not g.pinned and not g.archived and not any(e["kind"] == "group_updated" for e in store.chat())):
                    store.group.pinned = True
                    self.store.update_group(store)
                dispatch_notices.group_created(self, store)
                active = self._running.get(g.id)
                for task in store.tasks():
                    if active and active.task_id == task["id"]:
                        continue
                    if task["status"] == "running" and checkpoint.path_for(store,task["id"]).is_file():
                        task.update(status="paused", active=[])
                        store.save_task(task)
                        store.append("task_paused",task_id=task["id"])
                    elif task["status"] == "running":
                        task.update(status="interrupted", finished_at=now(), active=[])
                        store.save_task(task)
                        store.append("task_finished",task_id=task["id"],status="interrupted")
                    origin = legacy.get(task["id"])
                    dispatch_notices.task_receipt(self, store, task, legacy_origin=origin)
                    dispatch_notices.task_outcome(self, store, task, legacy_origin=origin)
                self._advance(store)

    def assistant(self):
        with self._lock:
            for g in self.store.groups():
                if g.kind == "assistant":
                    return self.summary(self.group(g.id))
            return self.create_group("工作室助手", [{"id":"assistant","name":"工作室助手",
                "prompt":"Manage the user's Studio through its tools. Inspect current records, coordinate roles and assignments, and manage conversations, deliverables and trash at the requested scope."}],
                "assistant", kind="assistant")

    def decide_approval(self, group_id, approval_id, decision):
        from .assistant import decide_approval
        store = self.group(group_id)
        if store.group.kind != "assistant":
            raise StudioError("Confirmations belong to the Studio assistant.", 404)
        return decide_approval(self, store, approval_id, decision)

    def dispatch_status(self, task_id):
        store, task = self.find_task(task_id)
        return {"id":task_id,"group_id":store.group.id,"status":task["status"],
                "final_answer":task.get("final_answer",""),"changes":task_changes(store,task_id)}

    def await_dispatch(self, gid, tid, source_id, parent_id):
        """Wait for the actual child outcome, including snapshot/evaluation, without model polling."""
        target = self.group(gid)
        with self._dispatch_changed:
            while True:
                parent = self._running.get(source_id)
                if parent and parent.task_id == parent_id and not parent.cancel.is_set():
                    parent.control.boundary()
                if self._closed or not parent or parent.task_id != parent_id or parent.cancel.is_set():
                    raise StudioError("The dispatching task was stopped.")
                task = target.load_task(tid)
                child = self._running.get(gid)
                if task["status"] not in ("queued","running","paused") and (not child or child.task_id != tid):
                    return self.dispatch_status(tid)
                self._dispatch_changed.wait()

    def find_task(self, tid):
        if not re.fullmatch(r"t-[a-f0-9]{12}", tid):
            raise StudioError("Unknown task",404)
        for group in self.store.conversations():
            store = self.group(group.id)
            if (store.root/"tasks"/tid/"task.json").is_file():
                return store, store.load_task(tid)
        raise StudioError("Unknown task",404)

    def task_detail(self, tid, *, include_activity=True):
        store, record = self.find_task(tid)
        trace = store.task_dir(tid)/"trace.jsonl"
        activity = []
        if include_activity and trace.exists():
            with trace.open(encoding="utf-8") as stream:
                activity = [json.loads(line) for line in stream]
        events = [e for e in store.chat() if e.get("task_id") == tid]
        run = self._running.get(store.group.id)
        pausing = bool(run and run.task_id == tid and run.control.requested.is_set())
        return {"task":record, "plan_view":plan_view(record, events), "pausing":pausing,"recoverable":recovery.eligible(store, record),"events":events,"activity":activity,"changes":task_changes(store,tid),
                "has_snapshot":(store.root/"tasks"/tid/"artifacts.zip").is_file(),
                "diagnostics":[e for e in activity if e.get("type") in ("loop_nudge","loop_stuck","error")
                               or (e.get("type")=="end" and e.get("status") not in ("completed","dispatched"))]}

    def link_plan_evidence(self, tid, links):
        """Attach existing work to stable plan IDs without editing the work or issuing a sign-off."""
        with self._lock:
            store, task = self.find_task(tid)
            plan = task.get("plan") or {}
            if not plan.get("linked") or not isinstance(links, list) or not 1 <= len(links) <= 40:
                raise StudioError("Expected 1–40 evidence links for a plan with stable step IDs.")
            steps = {s["id"]:s for s in plan["steps"]}
            events = {e["seq"]:e for e in store.chat() if e.get("task_id") == tid}
            view = plan_view(task, list(events.values()))
            existing = {(item["seq"], step["id"]) for step in view["steps"] for item in step["history"]}
            additions = []
            for link in links:
                if not isinstance(link, dict) or type(link.get("source_seq")) is not int:
                    raise StudioError("Each link needs a source event sequence.")
                event = events.get(link["source_seq"], {})
                keys = link.get("step_ids")
                if (not isinstance(keys, list) or not 1 <= len(keys) <= 20
                        or any(not isinstance(key, str) or key not in steps for key in keys)):
                    raise StudioError("Choose existing step IDs in this task.")
                if event.get("kind") == "report":
                    assignment = events.get(event.get("assignment_seq"), {})
                    if assignment.get("kind") != "delegation" or assignment.get("assignee") != event.get("agent"):
                        raise StudioError("The report needs its original assignment.")
                elif event.get("kind") in ("publish", "final") and event.get("agent") == task["primary"]:
                    if any(steps[key].get("owner") not in (None, task["primary"]) for key in keys):
                        raise StudioError("Attach lead work to a lead-owned or unassigned step.")
                else:
                    raise StudioError("Choose a report, lead publication or final delivery from this task.")
                new = [key for key in dict.fromkeys(keys) if (event["seq"], key) not in existing]
                if new:
                    additions.append({"source_seq":event["seq"], "step_ids":new})
                    existing.update((event["seq"], key) for key in new)
            if additions:
                store.append("plan_evidence", task_id=tid, links=additions)
            return {"links_added":sum(len(link["step_ids"]) for link in additions)}

    def trash(self, gid):
        with self._lock:
            store = self.group(gid)
            affected = [store] if store.parent else self.store.sessions(store)
            if store.group.kind == "assistant" or any(s.group.id in self._running or s.previews.drafts for s in affected):
                raise StudioError("Cannot move an active conversation or assistant to trash",409)
            self.store.trash(store)
            return {"trashed":gid}


    def _run(self, group_id: str, task: TeamTask, running: Running) -> None:
        store = task.store
        try:
            try:
                result = task.run()
            except checkpoint.PauseRequested:
                with self._lock:
                    if running.cancel.is_set():
                        task._update(status="cancelled", active=[], finished_at=now())
                        store.append("task_finished",task_id=task.task_id,status="cancelled")
                    else:
                        checkpoint.save(checkpoint.path_for(store,task.task_id),task.continuation_state())
                        task._update(status="paused", active=[])
                        store.append("task_paused",task_id=task.task_id,agent=task.primary)
                        # Make the visible playback control usable as soon as the pause is committed.
                        del self._running[group_id]
                        self._dispatch_changed.notify_all()
                return
            try:
                snapshot(store, task.task_id)
                result["evaluation"] = evaluate(store, task.options.get("checks", []), task.settings)
                if store.group.folder:
                    published = {c["path"] for c in task_changes(store, task.task_id)}
                    with self._folder_sync_lock:
                        result["folder_warnings"] = sync(store, importing=False, key=task.settings.api_key,
                                                         published=published)
                else:
                    result["folder_warnings"] = []
            except (ValueError, OSError) as exc:
                result["delivery_warning"] = str(exc)
            store.save_task(result)
            for warning in result.get("folder_warnings", []):
                store.append("system", task_id=task.task_id, text=warning)
            self._retrospective(store, task, result)
        except Exception as exc:  # noqa: BLE001 - recorded in the chat, never crashes the server
            store.append("task_finished", task_id=task.task_id, status="failed", error=f"{type(exc).__name__}: {exc}")
            try:
                record = store.load_task(task.task_id)
                record.update(status="failed", error=f"{type(exc).__name__}: {exc}", active=[])
                store.save_task(record)
            except (OSError, ValueError):
                pass
        finally:
            with self._lock:
                if self._running.get(group_id) is running:
                    try:
                        dispatch_notices.task_outcome(self, store, store.load_task(task.task_id))
                    finally:
                        del self._running[group_id]
                        self._dispatch_changed.notify_all()
                        self._advance(store)

    def _retrospective(self, store, task: TeamTask, record: dict) -> None:
        """Draft lessons for one-click approval; never affects the task's outcome."""
        if (not task.settings.team.retrospective or store.group.kind == "assistant"
                or record.get("status") not in ("completed", "incomplete", "failed")):
            return
        try:
            from .retrospective import draft_and_propose
            entries = draft_and_propose(self, store, record, task.provider)
            if entries:
                record["lessons"] = [e["id"] for e in entries]
                store.save_task(record)
        except Exception as exc:  # noqa: BLE001 - a retrospective is optional
            store.trace(task.task_id, {"type": "retrospective_failed", "error": f"{type(exc).__name__}: {exc}"})

    def _activity(self, running: Running, event: dict) -> None:
        with running.lock:
            if event.get("type") == "delta" and running.activity and running.activity[-1].get("type") == "delta" \
                    and running.activity[-1].get("stream_id") == event.get("stream_id") \
                    and event.get("phase") == running.activity[-1].get("phase") == "delta":
                running.activity[-1]["text"] += event.get("text", "")
                running.activity[-1]["seq"] = running.activity_seq = running.activity_seq + 1
                return
            running.activity_seq += 1
            running.activity.append({**event, "seq": running.activity_seq})

    def pause_task(self, task_id):
        with self._lock:
            room, record = self.find_task(task_id)
            if record["status"] == "paused":
                return {"task_id":task_id,"status":"paused"}
            run = self._running.get(room.group.id)
            if not run or run.task_id != task_id or run.cancel.is_set() or record["status"] not in ("queued","running"):
                raise StudioError("该任务当前无法暂停。",409)
            run.control.requested.set()
            self._dispatch_changed.notify_all()
            return {"task_id":task_id,"status":"pausing"}

    def resume_task(self, task_id):
        with self._lock:
            room, record = self.find_task(task_id)
            self._require_available(room)
            run = self._running.get(room.group.id)
            if run and run.task_id == task_id and not run.control.requested.is_set():
                return {"task_id":task_id,"status":"running"}
            if run or record["status"] != "paused":
                raise StudioError("该任务尚未停在可继续的断点。",409)
            try:
                saved = checkpoint.load(checkpoint.path_for(room,task_id),task_id)
            except (OSError,ValueError) as exc:
                raise StudioError(f"读取断点失败：{exc}",409) from None
            self._start(room,record,saved)
            return {"task_id":task_id,"status":"running"}

    def recover_task(self, task_id):
        with self._lock:
            room, _ = self.find_task(task_id)
            return self._recover(room, task_id, "从已保存进度继续任务 " + task_id, [], {}, {})

    def _recover(self, room, task_id, message, refs, receipt, overrides):
        # Called under the same lock as task submission. A stale tab or a second click
        # resolves to the existing successor even after a process restart.
        self._require_available(room)
        record = room.load_task(task_id)
        if not recovery.eligible(room, record):
            raise StudioError("该任务没有可用于续作的中断记录。", 409)
        tasks = room.tasks()
        for task in tasks:
            if task.get("continued_from") == task_id:
                return {"route":"received","task_id":task["id"],"continued_from":task_id}
        options = {**record.get("options", {}), **overrides}
        settings, mode = self._task_settings(room, options)
        primary = record.get("primary", room.group.lead)
        if primary not in {m.id for m in room.group.members}:
            primary = room.group.lead
        result = self._submit(room, message, record["text"], primary, refs, options, settings, mode,
                              receipt=receipt, continued_from=task_id, dispatched_by=record.get("dispatched_by"))
        return {**result, "continued_from":task_id}

    def cancel(self, group_id: str) -> dict:
        with self._lock:
            running = self._running.get(group_id)
            if running is None:
                return {"cancelled": False}
            running.cancel.set()
            self._dispatch_changed.notify_all()
            self.group(group_id).append("system", text="The requester stopped the task.", task_id=running.task_id)
            return {"cancelled": True, "task_id": running.task_id}

    def wait(self, group_id: str, timeout: float | None = None) -> None:
        running = self._running.get(group_id)
        if running and running.thread:
            running.thread.join(timeout)

    # -- views ------------------------------------------------------------
    def state(self, group_id: str, after: int = 0, activity_after: int = 0) -> dict:
        store = self.group(group_id)
        running = self._running.get(group_id)
        live = None
        events = None
        if running is not None:
            with running.lock:
                activity = [dict(e) for e in running.activity if e["seq"] > activity_after]
                cursor = running.activity_seq
            try:
                record = store.load_task(running.task_id)
            except (OSError, ValueError):
                record = {}
            live = {"pausing":running.control.requested.is_set(), "task_id": running.task_id, "primary": running.primary, "active": record.get("active", []),
                    "active_modes": record.get("active_modes", {}),
                    "question": running.channel.pending(), "mailboxes":running.channel.enabled,
                    "interrupts":running.channel.interrupts, "mail":running.channel.recent(), "activity": activity[-400:], "activity_seq": cursor,
                    "meter": running.meter.snapshot() if running.meter is not None else None}
            if (record.get("plan") or {}).get("linked"):
                events = store.chat(min(after, record.get("trigger_seq", 1) - 1))
                live["plan"] = plan_view(record, events)
        return {"group": self.summary(store), "events": store.chat(after) if events is None else
                [e for e in events if e["seq"] > after], "live": live}

    def files(self, group_id: str) -> dict:
        store = self.group(group_id)
        return {"files": store.project.files(), "history": store.project.history(100)}

    def read_file(self, group_id: str, rel: str) -> Path:
        store = self.group(group_id)
        try:
            path = store.project.resolve(rel)
        except ValueError:
            raise StudioError("Invalid path.", 400) from None
        if not path.is_file():
            raise StudioError("File not found.", 404)
        return path

    def archive(self, group_id: str) -> bytes:
        store = self.group(group_id)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for item in store.project.files():
                archive.write(store.project.root / item["path"], item["path"])
        return buffer.getvalue()

    def tasks(self, group_id: str) -> list[dict]:
        return self.group(group_id).tasks()

    @contextmanager
    def writing_request(self):
        with self._lock:
            if self._closed:
                raise StudioError("工作室正在切换版本，请稍后重试。", 503)
            self._active_requests += 1
        try:
            yield
        finally:
            with self._dispatch_changed:
                self._active_requests -= 1
                self._dispatch_changed.notify_all()

    @property
    def busy(self):
        with self._lock:
            return bool(self._running or self._active_requests)

    def drain_for_update(self):
        with self._dispatch_changed:
            self.update_pending = True
            self._dispatch_changed.wait_for(lambda: not self.busy)
            # Admit no new writes between the idle decision and listener shutdown.
            self._closed = True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            runs = list(self._running.values())
            for running in runs:
                running.control.requested.set()
            self._dispatch_changed.notify_all()
        for running in runs:
            if running.thread:
                running.thread.join()
