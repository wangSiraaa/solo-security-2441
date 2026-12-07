"""修裱标注：从“已确实修回的页”开出可查验的施作边界。

术语与既有档案系统一一对应：

- 合成书影（composite image）：某张恢复单里**核对通过**的相邻两页所拼成的画面。
  工作台只认 ``delivered_pages``，``failed_pages`` 不进入可施作边界。
- 折印（crease mark）：落在两页接缝附近的可写区段上的标注。
- 卷次（generation）/ 页幅（page extent）/ 校次（review round）/ 经签任务（signed task）：
  共同决定每一次施作的可写区段；边界一旦保存，其它角色不能凭“再确认一次”而扩权。
- 受托施作者（implementer）只能写**自己这一侧**的接缝带；相邻页另一侧属于早班，
  只能作为“已进入复查的相邻标注”被读取、被保留，不能由受托者改写。
- 隔离层（isolation layer）：旁页写批晚于离线准备时，受托者的有限标记先入隔离层，
  恢复联络后按版次并入；这是本模块唯一采用的一路交付方式。

可复看性：

- 每个版本里同时保存 ``original_pages``（已核准的原始书影，永不变更）与
  ``proof_pages``（校对页 / 当前可读的合成书影），重开程序后仍能读回。
- 每条标记 / 临时保护记录都带 ``image_ref``（卷号+代+页号+摘要），可按摘要
  找回其所对应的实际书影。
"""


import uuid
from datetime import datetime

from .crypto import page_digest


BAND = 8                       # 接缝带宽度（字符）
TASK_SIGNED = "signed"
MARK_IN_REVIEW = "in_review"
MARK_APPROVED = "approved"
MARK_DEFERRED = "deferred"
MARK_MERGED = "merged"


class RestorationError(Exception):
    pass


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _text_digest(volume_id: str, page_no: int, text: str) -> str:
    return page_digest(volume_id, page_no, text.encode("utf-8"))


def _restoration(ledger: dict) -> dict:
    return ledger.setdefault("restoration", {
        "tasks": {},
        "scopes": {},
        "versions": {},
        "marks": {},
        "protections": {},
        "layers": {},
    })


class RestorationBoard:
    """恢复工作台上的修裱施作端（与 Workbench 共用同一份账本与锁）。"""

    def __init__(self, storage, workbench=None):
        self.storage = storage
        self.workbench = workbench
        self.ledger = storage.load_ledger()

    # ------------------------------------------------------------------ 读
    def _reload(self) -> dict:
        self.ledger = self.storage.load_ledger()
        return self.ledger

    def _mutate(self, fn):
        """在跨进程锁内重读账本、修改、原子写回。"""
        with self.storage.ledger_lock():
            self.ledger = self.storage.load_ledger()
            _restoration(self.ledger)
            result = fn(self.ledger["restoration"])
            self.storage.save_ledger(self.ledger)
            return result

    def _scope(self, store: dict, scope_id: str) -> dict:
        if scope_id not in store["scopes"]:
            raise RestorationError(f"未知施作边界 {scope_id}")
        return store["scopes"][scope_id]

    def _current_version(self, store: dict, scope: dict) -> dict:
        return store["versions"][scope["current_version_id"]]

    # ------------------------------------------------------------- 经签任务
    def sign_task(self, task_id: str, *, volume_id: str, order_id: str,
                  page_extent, review_round: int, implementer: str,
                  reviewer: str) -> dict:
        """把一张恢复单（经签任务）落实到卷次、页幅、校次与可施作者。

        只接受实际恢复单里核对通过的相邻两页；不得越过 `delivered_pages`。
        """
        extent = list(page_extent)
        if len(extent) != 2 or extent[1] != extent[0] + 1:
            raise RestorationError("页幅必须是一对相邻页（如 [1,2]）")

        def op(store):
            order = self._order(order_id)
            if order["volume_id"] != volume_id:
                raise RestorationError("恢复单卷号与任务卷号不符")
            vol = self._ledger()["volumes"].get(volume_id)
            if vol is None:
                raise RestorationError(f"账本中没有卷 {volume_id}")
            if order["generation"] != vol["generation"]:
                raise RestorationError("恢复单代际与当前卷次不符")
            delivered = {p["page_no"]: p for p in order["delivered_pages"]}
            for pn in extent:
                if pn not in delivered:
                    raise RestorationError(
                        f"第 {pn} 页未在恢复单中核对通过，不能进入可施作边界"
                    )
            for name in (implementer, reviewer):
                if name not in self._ledger()["custodians"]:
                    raise RestorationError(f"未知保管人/角色：{name}")
            if implementer == reviewer:
                raise RestorationError("施作者与复查者必须分离，不得同一人")
            if task_id in store["tasks"]:
                raise RestorationError(f"任务 {task_id} 已存在")
            task = {
                "task_id": task_id,
                "volume_id": volume_id,
                "generation": vol["generation"],
                "order_id": order_id,
                "page_extent": extent,
                "review_round": int(review_round),
                "implementer": implementer,
                "reviewer": reviewer,
                "status": TASK_SIGNED,
                "signed_by": reviewer,
                "signed_at": _now(),
            }
            store["tasks"][task_id] = task
            return task

        return self._mutate(op)

    def _ledger(self):
        return self.ledger

    def _order(self, order_id: str) -> dict:
        orders = self._ledger().get("recovery_orders", {})
        if order_id not in orders:
            raise RestorationError(f"恢复单 {order_id} 不存在")
        return orders[order_id]

    # ------------------------------------------------------------- 施作边界
    def _derive_segments(self, original_pages: list[dict], extent: list[int],
                         implementer: str, custodians: dict) -> dict:
        """由卷次/页幅/施作者角色推出可写区段。

        相邻两页在接缝处各有一条接缝带（宽度至多 BAND 字符）：
          - 较早页 -> 结尾带 (len-BAND, len)
          - 较晚页 -> 开头带 (0, BAND)
        受托者按其份位落在其中一页上：份位 1 写较早页结尾带，份位 2 写较晚页开头带……
        究竟“哪一块”可改，由角色决定；另一侧只读保留。
        """
        left, right = extent
        pages = {p["page_no"]: p for p in original_pages}
        if left not in pages or right not in pages:
            raise RestorationError("页幅中有页面不在已核准原始书影内")
        index = custodians[implementer]["index"]
        writer_page = extent[(index - 1) % 2]

        segments = []
        for pn, side in ((left, "tail"), (right, "head")):
            text = pages[pn]["text"]
            length = len(text)
            if side == "tail":
                span = [max(0, length - BAND), length]
            else:
                span = [0, min(length, BAND)]
            writable = pn == writer_page
            segments.append({
                "page_no": pn,
                "digest": pages[pn]["digest"],
                "length": length,
                "side": side,
                "band": BAND,
                "span": span,
                "writable": writable,
            })
        boundary = {
            "left_page": left,
            "right_page": right,
            "crease_at": (left, right),
            "implementer": implementer,
            "writer_page": writer_page,
            "writable_side": next(s["side"] for s in segments if s["writable"]),
            "readonly_page": right if writer_page == left else left,
        }
        return {
            "boundary": boundary,
            "segments": segments,
            "writer_page": writer_page,
            "allowed_pages": [writer_page],
        }

    def open_scope(self, task_id: str, *,
                   page_extent=None, implementer=None,
                   reason: str = "初次开界") -> dict:
        """以经签任务开出可查验的施作边界。

        ``page_extent`` / ``implementer`` 只能在显式的“重新概括”时改动；
        改动会写进 scope 历史并递增 revision，因此实际保存的边界发生变化，
        但不能靠相邻位置的双人确认来悄悄扩权（见 confirm_position）。
        """
        def op(store):
            task = store["tasks"].get(task_id)
            if task is None:
                raise RestorationError(f"任务 {task_id} 未签，不能开界")
            if task["status"] != TASK_SIGNED:
                raise RestorationError("任务未处于已签状态")

            extent = list(page_extent if page_extent is not None else task["page_extent"])
            impl = implementer or task["implementer"]
            if len(extent) != 2 or extent[1] != extent[0] + 1:
                raise RestorationError("页幅必须是一对相邻页")
            if impl not in self._ledger()["custodians"]:
                raise RestorationError(f"未知施作者角色：{impl}")

            order = self._order(task["order_id"])
            delivered = {p["page_no"]: p for p in order["delivered_pages"]}
            original_pages = []
            for pn in extent:
                if pn not in delivered:
                    raise RestorationError(f"第 {pn} 页未核对通过，不能开界")
                d = delivered[pn]
                original_pages.append({
                    "page_no": pn,
                    "digest": d["digest"],
                    "text": d["text"],
                })

            scope_id = f"SCP_{task_id}"
            existing = store["scopes"].get(scope_id)
            if existing is not None:
                old = {k: existing[k] for k in (
                    "revision", "page_extent", "implementer", "boundary",
                    "writer_page", "segments")}
                revision = old["revision"] + 1
                history = existing["history"]
            else:
                old = None
                revision = 1
                history = []

            derived = self._derive_segments(
                original_pages, extent, impl, self._ledger()["custodians"]
            )

            scope = {
                "scope_id": scope_id,
                "task_id": task_id,
                "volume_id": task["volume_id"],
                "generation": task["generation"],
                "order_id": task["order_id"],
                "review_round": task["review_round"],
                "page_extent": extent,
                "implementer": impl,
                "revision": revision,
                "status": "open",
                "boundary": derived["boundary"],
                "segments": derived["segments"],
                "writer_page": derived["writer_page"],
                "allowed_pages": derived["allowed_pages"],
                "original_pages": original_pages,
                "created_at": existing["created_at"] if existing else _now(),
                "updated_at": _now(),
            }
            if old is not None:
                history = list(history)
                history.append({
                    "at": _now(),
                    "event": "rescope",
                    "reason": reason,
                    "old": old,
                    "new": {
                        "revision": revision,
                        "page_extent": extent,
                        "implementer": impl,
                        "boundary": derived["boundary"],
                        "writer_page": derived["writer_page"],
                        "segments": derived["segments"],
                    },
                })

            scope["history"] = history

            # 每次开界/重概括都落一个可复看版本：原始书影 + 校对页。
            # 重概括换了页幅/角色，旧版本作为历史保留，新版本对齐新的可写边界。
            version = self._new_version(
                store, scope, original_pages, original_pages, [],
                revision=revision
            )
            scope["current_version_id"] = version["version_id"]
            if existing is None:
                store["layers"][scope_id] = []
            else:
                # 只保留仍落在新页幅内的延后标记，其余随旧版归档
                store["layers"][scope_id] = [
                    mid for mid in store["layers"].get(scope_id, [])
                    if store["marks"][mid]["page_no"] in extent
                ]

            store["scopes"][scope_id] = scope
            return scope

        return self._mutate(op)

    def _new_version(self, store, scope, pages, proof_pages, applied_marks, revision):
        version_id = _new_id("VER")
        version = {
            "version_id": version_id,
            "scope_id": scope["scope_id"],
            "task_id": scope["task_id"],
            "volume_id": scope["volume_id"],
            "generation": scope["generation"],
            "review_round": scope["review_round"],
            "revision": revision,
            "pages": [dict(p) for p in pages],
            "original_pages": [dict(p) for p in scope["original_pages"]],
            "proof_pages": [dict(p) for p in proof_pages],
            "marks_applied": list(applied_marks),
            "created_at": _now(),
        }
        store["versions"][version_id] = version
        return version

    # ----------------------------------------------------------- 标记 / 施作
    def _find_page(self, store, scope, page_no):
        ver = self._current_version(store, scope)
        for p in ver["pages"]:
            if p["page_no"] == page_no:
                return p
        raise RestorationError(f"当前施作副本中没有第 {page_no} 页")

    def _neighbor(self, scope, page_no):
        left, right = scope["boundary"]["left_page"], scope["boundary"]["right_page"]
        return right if page_no == left else left

    def _image_ref(self, scope, page_no, digest):
        return {
            "volume_id": scope["volume_id"],
            "generation": scope["generation"],
            "order_id": scope["order_id"],
            "page_no": page_no,
            "digest": digest,
        }

    def stage_review_mark(self, scope_id: str, *, actor: str, page_no: int,
                          digest: str, span, replacement: str,
                          shift: str = "早班") -> dict:
        """早班修裱已在相邻页落一段标记，并对核验员生效（in_review）。

        这段标记属于相邻侧，受托者只能读、只能据以判定边界，不能改写它。
        """
        def op(store):
            scope = self._scope(store, scope_id)
            if page_no not in (scope["boundary"]["left_page"], scope["boundary"]["right_page"]):
                raise RestorationError("标记页不在本边界相邻两页内")
            cur = self._find_page(store, scope, page_no)
            if cur["digest"] != digest:
                raise RestorationError("动作未绑定到当前施作副本（摘要不符）")
            start, end = int(span[0]), int(span[1])
            if not (0 <= start <= end <= len(cur["text"])):
                raise RestorationError("标记区段越界")
            mark = {
                "mark_id": _new_id("MRK"),
                "scope_id": scope_id,
                "actor": actor,
                "role": f"{shift}修裱",
                "kind": "review",
                "page_no": page_no,
                "image_ref": self._image_ref(scope, page_no, digest),
                "span": [start, end],
                "replacement": replacement,
                "original_slice": cur["text"][start:end],
                "status": MARK_IN_REVIEW,
                "created_at": _now(),
            }
            store["marks"][mark["mark_id"]] = mark
            return mark

        return self._mutate(op)

    def apply_mark(self, scope_id: str, *, actor: str, page_no: int,
                   digest: str, span, replacement: str) -> dict:
        """受托施作者提交一次有限变更。

        校验依次为：
          1. 现场身份：actor 必须是本边界经签的 implementer；
          2. 确切书影：page_no 属于本人可写区段，摘要必须等于当前施作副本；
          3. 当前施作副本：bound 摘要 == 当前版本该页摘要 == 原始书影摘要；
          4. 相邻标注：相邻页必须已有“已进入复查的相邻标注”（in_review），
             否则本次入隔离层、记为延后（deferred），留待恢复联络后按版次并入；
          5. 有限变更：替换区段必须完全落在可写接缝带内；不可写部分原样保留。
        """
        def op(store):
            scope = self._scope(store, scope_id)
            if actor != scope["implementer"]:
                raise PermissionError(
                    f"现场身份不符：{actor} 不是本边界经签施作者 {scope['implementer']}"
                )
            if page_no not in scope["allowed_pages"]:
                raise PermissionError(
                    f"第 {page_no} 页不在 {actor} 的可写区段内（旁侧只读保留）"
                )
            seg = next(s for s in scope["segments"] if s["page_no"] == page_no)
            cur = self._find_page(store, scope, page_no)
            if cur["digest"] != digest:
                raise RestorationError("提交动作未绑定到当前施作副本（摘要不符，副本可能已换代）")

            # 可写接缝带以**当前**施作副本长度重算，避免因旁侧已并版而错判宽度
            start, end = int(span[0]), int(span[1])
            length = len(cur["text"])
            if seg["side"] == "tail":
                lo, hi = max(0, length - seg["band"]), length
            else:
                lo, hi = 0, min(length, seg["band"])
            if not (lo <= start <= end <= hi):
                raise RestorationError(
                    f"变更区段 {span} 超出可写接缝带 [{lo},{hi}]，不可写部分不得改动"
                )
            if not isinstance(replacement, str):
                raise RestorationError("替换内容必须是文本")

            neighbor = self._neighbor(scope, page_no)
            neighbor_mark = next(
                (m for m in store["marks"].values()
                 if m["scope_id"] == scope_id
                 and m["page_no"] == neighbor
                 and m["status"] == MARK_IN_REVIEW),
                None,
            )

            mark = {
                "mark_id": _new_id("MRK"),
                "scope_id": scope_id,
                "actor": actor,
                "role": "受托施作者",
                "kind": "implementer",
                "page_no": page_no,
                "image_ref": self._image_ref(scope, page_no, digest),
                "span": [start, end],
                "replacement": replacement,
                "original_slice": cur["text"][start:end],
                "neighbor_mark_id": neighbor_mark["mark_id"] if neighbor_mark else None,
                "created_at": _now(),
            }

            if neighbor_mark is None:
                # 旁页写批晚于离线准备：先入隔离层，延后并版。
                mark["status"] = MARK_DEFERRED
                store["marks"][mark["mark_id"]] = mark
                store["layers"].setdefault(scope_id, []).append(mark["mark_id"])
                return self._decision(store, scope, mark, "deferred")

            mark["status"] = MARK_MERGED
            store["marks"][mark["mark_id"]] = mark
            self._merge_into_new_version(store, scope, [mark])
            return self._decision(store, scope, mark, "approved")

        return self._mutate(op)

    def _merge_into_new_version(self, store, scope, marks):
        """按版次把标记并入新的完整可查版本；原始书影与不可写部分保持不变。"""
        prev = self._current_version(store, scope)
        pages = [dict(p) for p in prev["pages"]]
        by_page = {p["page_no"]: p for p in pages}
        for m in marks:
            page = by_page[m["page_no"]]
            s, e = m["span"]
            text = page["text"]
            new_text = text[:s] + m["replacement"] + text[e:]
            # 不可写部分必须原样保留：区段外的前后缀逐字节相同
            if new_text[:s] != text[:s] or new_text[len(new_text) - (len(text) - e):] != text[e:]:
                raise RestorationError("变更波及不可写部分，拒绝并入")
            page["text"] = new_text
            page["digest"] = _text_digest(scope["volume_id"], page["page_no"], new_text)

        applied = list(prev["marks_applied"]) + [m["mark_id"] for m in marks]
        for m in marks:
            m["status"] = MARK_MERGED
            m["merged_into_version"] = None  # 稍后回填
        version = self._new_version(
            store, scope, pages,
            proof_pages=[dict(p) for p in pages],
            applied_marks=applied,
            revision=scope["revision"],
        )
        for m in marks:
            m["merged_into_version"] = version["version_id"]
        scope["current_version_id"] = version["version_id"]
        return version

    def _decision(self, store, scope, mark, decision):
        return {
            "decision": decision,
            "mark_id": mark["mark_id"],
            "scope_id": scope["scope_id"],
            "page_no": mark["page_no"],
            "span": mark["span"],
            "status": mark["status"],
            "current_version_id": scope["current_version_id"],
            "neighbor_mark_id": mark.get("neighbor_mark_id"),
        }

    # ---------------------------------------------------- 隔离层按版次并入
    def reconcile(self, scope_id: str) -> dict:
        """恢复联络后，把隔离层里已具备相邻复查标注的延后标记按版次并入。"""
        def op(store):
            scope = self._scope(store, scope_id)
            layer = store["layers"].setdefault(scope_id, [])
            merged, still = [], []
            for mark_id in list(layer):
                m = store["marks"][mark_id]
                neighbor = self._neighbor(scope, m["page_no"])
                ok = any(
                    n["scope_id"] == scope_id and n["page_no"] == neighbor
                    and n["status"] == MARK_IN_REVIEW
                    for n in store["marks"].values()
                )
                if ok:
                    merged.append(m)
                else:
                    still.append(mark_id)
            if merged:
                version = self._merge_into_new_version(store, scope, merged)
                for m in merged:
                    m["status"] = MARK_MERGED
                scope["current_version_id"] = version["version_id"]
            store["layers"][scope_id] = still
            return {
                "scope_id": scope_id,
                "merged": [m["mark_id"] for m in merged],
                "still_deferred": still,
                "current_version_id": scope["current_version_id"],
            }

        return self._mutate(op)

    # ------------------------------------------------- 保护记录 / 双人确认
    def confirm_position(self, scope_id: str, *, actor: str,
                         page_no: int, digest: str) -> dict:
        """两人各自确认相邻位置。

        确认只登记临时保护记录，**不会**扩大任何可写区段；扩权必须显式重概括
        （再次 open_scope），从而避免“两人都确认过”被当成一次权限扩大。
        """
        def op(store):
            scope = self._scope(store, scope_id)
            if actor not in self._ledger()["custodians"]:
                raise RestorationError(f"未知确认人：{actor}")
            if page_no not in (scope["boundary"]["left_page"], scope["boundary"]["right_page"]):
                raise RestorationError("确认的页面不在本边界内")
            cur = self._find_page(store, scope, page_no)
            if cur["digest"] != digest:
                raise RestorationError("确认未绑定到当前实际书影（摘要不符）")
            prot = {
                "prot_id": _new_id("PRT"),
                "scope_id": scope_id,
                "actor": actor,
                "page_no": page_no,
                "image_ref": self._image_ref(scope, page_no, digest),
                "kind": "position_confirmation",
                "status": "active",
                "created_at": _now(),
            }
            store["protections"][prot["prot_id"]] = prot
            return {
                "prot_id": prot["prot_id"],
                "allowed_pages": list(scope["allowed_pages"]),
                "widened": False,
                "revision": scope["revision"],
            }

        return self._mutate(op)

    # --------------------------------------------------------------- 读回/复看
    def readback(self, scope_id: str) -> dict:
        """同一入口读回：批准、延后、版本、可写边界。"""
        self._reload()
        store = _restoration(self.ledger)
        scope = self._scope(store, scope_id)
        ver = self._current_version(store, scope)
        marks = [m for m in store["marks"].values() if m["scope_id"] == scope_id]
        approved = [self._mark_view(m) for m in marks if m["status"] in (MARK_APPROVED, MARK_MERGED)]
        deferred = [self._mark_view(m) for m in marks if m["status"] == MARK_DEFERRED]
        return {
            "scope_id": scope_id,
            "revision": scope["revision"],
            "page_extent": scope["page_extent"],
            "implementer": scope["implementer"],
            "boundary": scope["boundary"],
            "segments": self._effective_segments(scope, ver),
            "allowed_pages": scope["allowed_pages"],
            "current_version_id": scope["current_version_id"],
            "approved": approved,
            "deferred": deferred,
            "version": {
                "version_id": ver["version_id"],
                "revision": ver["revision"],
                "pages": [dict(p) for p in ver["pages"]],
            },
        }

    def _mark_view(self, m):
        return {
            "mark_id": m["mark_id"],
            "page_no": m["page_no"],
            "span": m["span"],
            "replacement": m["replacement"],
            "status": m["status"],
            "image_ref": m["image_ref"],
        }

    def _effective_segments(self, scope, ver) -> list[dict]:
        """按当前施作副本长度重算每个接缝带，供读回时显示实际可写范围。"""
        out = []
        pages = {p["page_no"]: p for p in ver["pages"]}
        for s in scope["segments"]:
            length = len(pages[s["page_no"]]["text"])
            if s["side"] == "tail":
                span = [max(0, length - BAND), length]
            else:
                span = [0, min(length, BAND)]
            out.append({
                "page_no": s["page_no"],
                "side": s["side"],
                "span": span,
                "writable": s["writable"],
                "digest": pages[s["page_no"]]["digest"],
            })
        return out

    def review_material(self, scope_id: str, version_id: str = None) -> dict:
        """校对页与已核准原始书影都可日后复看。"""
        self._reload()
        store = _restoration(self.ledger)
        scope = self._scope(store, scope_id)
        vid = version_id or scope["current_version_id"]
        ver = store["versions"][vid]
        return {
            "scope_id": scope_id,
            "version_id": vid,
            "original_image": [dict(p) for p in ver["original_pages"]],
            "proof_pages": [dict(p) for p in ver["proof_pages"]],
        }

    def resolve_mark(self, mark_id: str) -> dict:
        """已签过的标记按摘要找回其所对应的实际书影。"""
        self._reload()
        store = _restoration(self.ledger)
        if mark_id not in store["marks"]:
            raise RestorationError(f"未知标记 {mark_id}")
        m = store["marks"][mark_id]
        ref = m["image_ref"]
        scope = store["scopes"][m["scope_id"]]
        page = next(
            p for p in scope["original_pages"]
            if p["page_no"] == ref["page_no"] and p["digest"] == ref["digest"]
        )
        return {
            "mark_id": mark_id,
            "status": m["status"],
            "image_ref": ref,
            "resolved_text": page["text"],
            "original_slice": m["original_slice"],
            "replacement": m["replacement"],
        }

    def resolve_protection(self, prot_id: str) -> dict:
        """临时保护记录按摘要找回其所对应的实际书影。"""
        self._reload()
        store = _restoration(self.ledger)
        if prot_id not in store["protections"]:
            raise RestorationError(f"未知保护记录 {prot_id}")
        prot = store["protections"][prot_id]
        ref = prot["image_ref"]
        scope = store["scopes"][prot["scope_id"]]
        page = next(
            p for p in scope["original_pages"]
            if p["page_no"] == ref["page_no"] and p["digest"] == ref["digest"]
        )
        return {
            "prot_id": prot_id,
            "image_ref": ref,
            "resolved_text": page["text"],
            "actor": prot["actor"],
            "status": prot["status"],
        }
