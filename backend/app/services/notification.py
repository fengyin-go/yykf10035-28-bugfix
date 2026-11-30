"""预警发布领域服务：多渠道分发、质量联动与航线预警通知。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class NotificationService(BaseModuleService):
    MODULE = "notification"
    ENTITY = "发布记录"
    OPERATION_TERM = "审核发布"
    LIST_FIELDS = ["预警内容", "发布范围", "发布渠道", "发布时间", "接收确认", "撤销条件", "发布状态", "备注说明"]
    REQUIRED_FIELDS = ["预警内容", "发布范围", "发布渠道"]
    STATUS_ORDER = ["草稿", "待审核", "已发布", "已撤销"]
    ACTION_RULES = {"审核发布": "已发布", "签派确认": "已发布", "追加接收": "草稿", "撤销发布": "已撤销"}
    NEGATIVE_ACTIONS = ["撤销发布"]

    # 接收确认回执流转：待确认 → 已确认 →（撤销时）已办结 / 提前终止
    RECEIPT_SETTLED = "已办结"
    RECEIPT_TERMINATED = "提前终止"
    RECEIPT_REVOKED_PENDING = "未确认已撤销"

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "签派确认":
            return self.confirm_receipt(entry_id)
        if action == "撤销发布":
            return self._revoke_action(entry_id)
        entry = self.get_entry(entry_id)
        if entry is not None and entry.get("status") == "已撤销":
            # 已撤销的通告不能被任何后续操作重新启用，只能重新登记新通告
            return None, f"{self.ENTITY} {entry_id} 已撤销，任何新登记都不能再使用该通告"
        return super().run_action(entry_id, action)

    def confirm_receipt(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """签派确认：按升级送达回执实际记录某个渠道是否确认。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if entry.get("status") == "已撤销":
            return None, f"{self.ENTITY} {entry_id} 已撤销，未领通告的签派员不能再确认"
        if entry.get("status") != "已发布":
            return None, f"{self.ENTITY} {entry_id} 尚未发布，不能签派确认"
        if entry.get("接收确认") == "已确认":
            return entry, f"{self.ENTITY} {entry_id} 的签派确认已受理，重复确认不重复登记"
        channel = str(entry.get("发布渠道", ""))
        entry["接收确认"] = "已确认"
        entry["pending"] = False
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        remark = entry.get("备注说明", "")
        entry["备注说明"] = f"{remark}；签派确认@{stamp}（渠道：{channel}）".strip("；")
        return entry, f"{self.ENTITY}已签派确认（渠道：{channel}）"

    def publish_by_channel(self, content: str, scope: str, channel: str, source: str = "") -> dict[str, Any]:
        """按渠道发布预警：系统通知、短信、邮件三种渠道。"""
        rows = store.rows(self.MODULE)
        next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        entry = {
            "id": next_id,
            "预警内容": content,
            "发布范围": scope,
            "发布渠道": channel,
            "发布时间": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "接收确认": "已发布" if channel == "系统通知" else "待确认",
            "撤销条件": "条件解除后撤销",
            "发布状态": "已发布",
            "备注说明": source,
            "status": "已发布",
            "pending": False,
            "abnormal": False,
        }
        rows.append(entry)
        return entry

    def publish_escalation_receipt(self, alert: dict[str, Any], old_level: str, new_level: str) -> dict[str, Any]:
        """升级送达回执：通告内容与真实升档相符，发布后等待签派确认。"""
        content = (
            f"航线{alert.get('航线编号', '')}预警等级由{old_level}升级为{new_level}"
            f"（{alert.get('预警类型', '')}，影响航段{alert.get('影响航段', '')}）"
        )
        entry = self.publish_by_channel(
            content=content,
            scope="签派中心",
            channel="系统通知",
            source=f"升级联动(route_alert#{alert.get('id')})",
        )
        entry["接收确认"] = "待确认"
        entry["撤销条件"] = "预警解除后撤销"
        entry["pending"] = True
        entry["abnormal"] = True
        return entry

    def find_unsettled_escalation_receipt(self, route_alert_id: int) -> dict[str, Any] | None:
        """返回该预警单尚未被签派确认的升级送达回执，用于升档重试去重。"""
        marker = f"升级联动(route_alert#{route_alert_id})"
        for row in store.rows(self.MODULE):
            if (
                marker in str(row.get("备注说明", ""))
                and row.get("status") == "已发布"
                and row.get("接收确认") != "已确认"
            ):
                return row
        return None

    def revoke_for_route_alert(self, route_alert_id: int) -> dict[str, int]:
        """办结指定航线预警已发渠道的撤销并回写结果。

        只处理该预警单当轮航段联动的通告；已受理的签派确认一律提前终止，
        其他航线已收到的通知维持原先结果。
        """
        marker = f"升级联动(route_alert#{route_alert_id})"
        revoked = 0
        terminated = 0
        for row in store.rows(self.MODULE):
            if marker in str(row.get("备注说明", "")) and row.get("status") == "已发布":
                if row.get("接收确认") == "已确认":
                    terminated += 1
                self._revoke_entry(row, outcome=self.RECEIPT_TERMINATED)
                revoked += 1
        return {"revoked": revoked, "terminated": terminated}

    def broadcast_to_channels(self, content: str, scope: str, channels: list[str] | None = None) -> dict[str, Any]:
        """向多个渠道同步广播同一条预警。返回各渠道发布结果。"""
        if channels is None:
            channels = ["系统通知", "短信", "邮件"]
        results = {}
        for ch in channels:
            entry = self.publish_by_channel(content, scope, ch, source="多播广播")
            results[ch] = {"id": entry["id"], "status": entry["status"]}
        return {"content": content, "channels": results}

    def generate_from_route_alert(self, route_alert_id: int) -> dict[str, Any] | None:
        """从航线预警生成发布通知。"""
        alert = store.find("route_alert", route_alert_id)
        if alert is None or alert.get("status") != "已发布":
            return None
        content = f"航线{alert.get('航线编号','')}发布{alert.get('预警等级','')}级预警：{alert.get('预警类型','')}，影响航段{alert.get('影响航段','')}"
        return self.publish_by_channel(
            content=content,
            scope="签派中心",
            channel="系统通知",
            source=f"航线预警联动(route_alert#{route_alert_id})"
        )

    def get_active_alerts(self) -> list[dict[str, Any]]:
        """返回当前所有已发布未撤销的活跃预警。"""
        return [
            r for r in store.rows(self.MODULE)
            if r.get("status") == "已发布"
        ]

    def revoke_by_source(self, source_pattern: str) -> int:
        """根据来源标注批量撤销相关预警。返回撤销数量。"""
        count = 0
        for r in store.rows(self.MODULE):
            if source_pattern in r.get("备注说明", "") and r.get("status") == "已发布":
                self._revoke_entry(r, outcome=self.RECEIPT_SETTLED)
                count += 1
        return count

    def _revoke_action(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """撤销发布：办结已发渠道的撤销并回写结果。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if entry.get("status") == "已撤销":
            return entry, f"{self.ENTITY} {entry_id} 已撤销，无需重复撤销"
        self._revoke_entry(entry, outcome=self.RECEIPT_SETTLED)
        return entry, f"{self.ENTITY}已撤销发布"

    def _revoke_entry(self, entry: dict[str, Any], *, outcome: str) -> None:
        """撤销单条通告并回写撤销结果；已受理的签派确认按 outcome 办结或提前终止。"""
        was_confirmed = entry.get("接收确认") == "已确认"
        entry["status"] = "已撤销"
        entry["发布状态"] = "已撤销"
        entry["pending"] = False
        entry["abnormal"] = True
        if was_confirmed:
            entry["接收确认"] = outcome
            remark = entry.get("备注说明", "")
            entry["备注说明"] = f"{remark}；原签派确认已受理，{outcome}（签收结果：已确认）"
        else:
            entry["接收确认"] = self.RECEIPT_REVOKED_PENDING
