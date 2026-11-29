"""会话/报告的本地显示名称；不改正文、上下文或诊断任务。"""
import re
from src.models.ai_session_scope import DUT_QUERY, DUT_REFERENCE, dut_label, target_label


def clean_title(value):
    return " ".join(str(value or "").replace(chr(96), "").split())


def report_theme(payload):
    event = payload.get("event") or {}
    return clean_title(event.get("detail")) or clean_title(payload.get("question")) or "诊断报告"


class AiRecordTitles:
    def __init__(self, store, emit):
        self.store, self.emit = store, emit

    def chat_entries(self, rows):
        names = self.store.record_titles("chat")
        report_names = self.store.record_titles("report")
        entries = []
        for row in rows:
            identifier = row["id"]
            title = names.get(identifier) or clean_title(row.get("title"))
            if not names.get(identifier) and (not title or re.fullmatch(r"(?:通道\d+|DUT\d+)排障", title)
                                              or title in ("新会话", "本机电脑排障", "普通问答", "多样机任务")
                                              or re.fullmatch(r"(?:本地业务 · DUT\d+(?:、DUT\d+)*|DUT\d+(?:、DUT\d+)* · 多样机任务)", title)):
                default = title if re.fullmatch(r"DUT\d+排障", title) or title.startswith('本地业务 · ') or title.endswith(' · 多样机任务') else "新会话"
                title = ""
                source = row.get("source_report_id")
                if source:
                    try:
                        title = report_names.get(source) or report_theme(self.store.report(source))
                    except ValueError:
                        pass  # 来源报告可独立删除，仍允许查看会话。
                if not title:
                    title = clean_title(self.store.first_chat_question(identifier)) or default
                    match = DUT_QUERY.match(title)
                    if match:
                        channels = {(row.get("target") or {}).get("channel"),
                                    *(t["channel"] for t in row.get("batch_targets", []))}
                        normalized = re.sub(DUT_REFERENCE, lambda m: dut_label(int(m[1]))
                                            if int(m[1]) in channels else m[0], match["targets"], flags=re.I)
                        title = title[:match.start("targets")] + normalized + title[match.end("targets"):]
            profile = row.get("profile") or {}
            entries.append(dict(id=identifier, title=clean_title(title), created=row.get("created", ""),
                                channel=(row.get("target") or {}).get("channel", ""), target_label=target_label(row),
                                provider=profile.get("provider", ""), model=profile.get("model", ""),
                                status=row.get("status", ""), cycle=0))
            if (row.get("source") or {}).get("kind") == "dingtalk":
                entries[-1]["origin"] = "钉钉 / " + row["source"].get("nickname", "") + " / " + row["source"].get("group", "")
            elif (row.get("source") or {}).get("kind") == "feishu":
                source = row["source"]
                entries[-1]["origin"] = ("飞书 / " + ("单聊" if source.get("chat_type") == "p2p" else "群聊")
                                         + " / " + source.get("sender", "") + " / " + source.get("group", ""))
        return entries

    def report_entries(self, rows):
        names = self.store.record_titles("report")
        return [dict(id=identifier, title=clean_title(names.get(identifier)) or report_theme(payload),
                     created=created, channel=payload.get("channel", ""),
                     provider=payload.get("provider", ""), model=payload.get("model", ""),
                     status=payload.get("status", ""), cycle=(payload.get("event") or {}).get("cycle", 0))
                for identifier, created, payload in rows]

    def rename(self, kind, identifier, value):
        try:
            title = clean_title(value)
            if not 1 <= len(title) <= 80:
                raise ValueError("名称须为1至80字")
            self.store.rename_record(kind, identifier, title)
        except Exception as exc:
            self.emit(f"[AI列表] {kind} {identifier} 重命名失败：{exc}")
            raise
        self.emit(f"[AI列表] {kind} {identifier} 重命名成功，已保存本地名称")
        return title
