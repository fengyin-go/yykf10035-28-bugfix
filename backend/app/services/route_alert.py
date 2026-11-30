"""航线预警领域服务：风险评估、升级与趋势分析联动。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class RouteAlertService(BaseModuleService):
    MODULE = "route_alert"
    ENTITY = "预警单"
    OPERATION_TERM = "确认发布"
    LIST_FIELDS = ["航线编号", "预警类型", "影响航段", "预警等级", "生效时间", "预计解除", "处置状态", "备注说明"]
    REQUIRED_FIELDS = ["航线编号", "预警类型", "影响航段"]
    STATUS_ORDER = ["草稿", "待确认", "已发布", "已解除"]
    ACTION_RULES = {"确认发布": "已发布", "升级预警": "已发布", "解除预警": "已解除"}
    NEGATIVE_ACTIONS = []
    LEVEL_ORDER = ["绿色", "黄色", "橙色", "红色"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "升级预警":
            return self._escalate_one_level(entry_id)
        if action == "解除预警":
            return self._cancel_alert(entry_id)
        entry, message = super().run_action(entry_id, action)
        if entry is not None and action == "确认发布":
            entry["处置状态"] = "已发布"
        return entry, message

    def _notification_service(self) -> Any:
        from app.services.notification import NotificationService
        return NotificationService()

    def _escalate_one_level(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """升级预警：每次只升一档，通告与真实升档相符。

        升档传输中断后重试：上一轮升级送达回执仍待签派确认时，
        视为同一操作的重试，不重复升档、不多发系统通知。
        """
        alert = self.get_entry(entry_id)
        if alert is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        notif_svc = self._notification_service()
        receipt = notif_svc.find_unsettled_escalation_receipt(entry_id)
        if receipt is not None:
            return alert, (
                f"升级送达回执通告#{receipt['id']}已送达、待签派确认，"
                "重试不重复升档、不多发通告"
            )
        current = str(alert.get("预警等级", ""))
        if current not in self.LEVEL_ORDER:
            return None, f"{self.ENTITY} {entry_id} 当前等级「{current}」无法识别，不能升级"
        if current == self.LEVEL_ORDER[-1]:
            return None, f"{self.ENTITY} {entry_id} 已是最高等级{current}，不能继续升级"
        new_level = self.LEVEL_ORDER[self.LEVEL_ORDER.index(current) + 1]
        alert["预警等级"] = new_level
        alert["status"] = "已发布"
        alert["处置状态"] = "已发布"
        alert["pending"] = True
        alert["备注说明"] = f"原等级{current}升级为{new_level};{alert.get('备注说明', '')}"
        notice = notif_svc.publish_escalation_receipt(alert, current, new_level)
        return alert, f"{self.ENTITY}已升级预警：{current}→{new_level}，送达回执通告#{notice['id']}"

    def _cancel_alert(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """解除预警：办结已发渠道的撤销并回写结果。

        已受理的签派确认与解除冲突时，确认回执按提前终止办结；
        只处理本预警单当轮航段联动的通告。
        """
        alert = self.get_entry(entry_id)
        if alert is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        alert["status"] = "已解除"
        alert["处置状态"] = "已解除"
        alert["pending"] = False
        result = self._notification_service().revoke_for_route_alert(entry_id)
        message = f"{self.ENTITY}已解除预警"
        if result["revoked"]:
            message += f"，办结{result['revoked']}条已发渠道撤销"
            if result["terminated"]:
                message += f"（{result['terminated']}条已受理签派确认提前终止）"
        return alert, message

    def assess_route_risk(
        self, route_id: str, observations: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """根据气象观测数据评估航线风险等级。"""
        if observations is None:
            observations = [
                r for r in store.rows("observation")
                if r.get("status") in ("已审核", "已封存")
            ]
        risks = {
            "低能见度": 0,  # 能见度<1000m
            "强风": 0,       # 风速>15m/s(简化为数值>15)
            "低温": 0,       # 气温<-20℃
            "低气压": 0,     # 气压<900hPa
        }
        for obs in observations:
            try:
                vis = float(obs.get("能见度", 9999))
                if vis < 1000:
                    risks["低能见度"] += 1
            except (ValueError, TypeError):
                pass
            try:
                wind = float(obs.get("风速风向", 0))
                if wind > 15:
                    risks["强风"] += 1
            except (ValueError, TypeError):
                pass
            try:
                temp = float(obs.get("气温", 0))
                if temp < -20:
                    risks["低温"] += 1
            except (ValueError, TypeError):
                pass
            try:
                pressure = float(obs.get("气压", 9999))
                if 0 < pressure < 900:
                    risks["低气压"] += 1
            except (ValueError, TypeError):
                pass
        total_hits = sum(risks.values())
        if total_hits >= 5:
            level = "红色"
        elif total_hits >= 3:
            level = "橙色"
        elif total_hits >= 1:
            level = "黄色"
        else:
            level = "绿色"
        return {
            "route_id": route_id,
            "risk_level": level,
            "risk_factors": {k: v for k, v in risks.items() if v > 0},
            "total_hits": total_hits,
        }

    def escalate_alert_level(self, alert_id: int, new_level: str) -> dict[str, Any] | None:
        """升级已有预警等级（跨模块接口按指定等级升档），同步签发升级送达回执。"""
        alert = self.get_entry(alert_id)
        if alert is None:
            return None
        current = str(alert.get("预警等级", ""))
        if current == new_level:
            return {"id": alert_id, "old_level": current, "new_level": new_level, "changed": False}
        alert["预警等级"] = new_level
        alert["status"] = "已发布"
        alert["处置状态"] = "已发布"
        alert["备注说明"] = f"原等级{current}升级为{new_level};{alert.get('备注说明','')}"
        notice = self._notification_service().publish_escalation_receipt(alert, current, new_level)
        return {
            "id": alert_id,
            "old_level": current,
            "new_level": new_level,
            "changed": True,
            "notice_id": notice["id"],
        }

    def batch_risk_assessment(self, route_ids: list[str]) -> list[dict[str, Any]]:
        """对多条航线执行批量风险评估，返回风险排序结果。"""
        results = [self.assess_route_risk(rid) for rid in route_ids]
        level_order = {"红色": 4, "橙色": 3, "黄色": 2, "绿色": 1}
        results.sort(key=lambda x: level_order.get(x["risk_level"], 0), reverse=True)
        return results
