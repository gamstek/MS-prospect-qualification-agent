"""Research questions derived from a retained, attributed experimental paper."""

from dataclasses import dataclass
import re

from . import util
from .academic_papers import paper_experiment_passages, paper_identity, paper_task_material
from .domain import AccessLevel, ClaimStatus, DocType, ObsStatus, Support, TaskStatus
from .errors import StoreError
from .operation_timeline import STAGE_LABELS, read_stage_times, summarize_stage_times, valid_batch_id


PROBE_CARD = "Q28"
_PHASES = {
    "measurement": ("S40", "送样 预约 上机 排期 运行记录"),
    "batch": ("S29", "批次 制备 返工 表征 数据回传"),
}
_GAP_SEARCH = {
    "time_conflict": "原始运行记录 批次台账 更正",
    "measurement_start": "交样 上机 实际测量时间 运行记录",
    "result_return": "测试完成 数据回传 报告交付 结果签核",
    "impact": "结果使用 实验调整 返工 延期 批次记录",
}
_FORM = (
    (re.compile(r"thin[- ]films?|薄膜", re.I), "薄膜"),
    (re.compile(r"single[- ]crystals?|单晶", re.I), "单晶"),
    (re.compile(r"powders?|粉末", re.I), "粉末"),
    (re.compile(r"pellets?|压片", re.I), "压片"),
)
_METHOD = re.compile(r"\b[A-Z][A-Z0-9-]{1,10}\b")
_RECRUITMENT = re.compile(r"招聘|招收.{0,8}(?:博士|学生)|招贤|诚聘|job opening|recruitment", re.I)
_ATTACHMENT_HINT = re.compile(r"附件|附表|台账下载|记录下载")
_DOCUMENT_TEMPLATE = re.compile(r"模板|示例|样例|填写说明|预约须知|预约规则|收费标准")
_OPERATING = re.compile(
    r"送样|接样|交样|出样|预约|上机|排期|排队|停机|积压|运行记录|测试须知|检测流程|测试流程|"
    r"批次.{0,10}(?:制备|返工|延期|放行)|复测|重测|(?:结果|数据|报告).{0,8}(?:回传|出具|交付)|"
    r"turnaround|sample submission|instrument schedule|retest", re.I)


@dataclass(frozen=True)
class ExperimentFocus:
    document_id: str
    paper_id: str
    material: str
    sample_form: str
    technique: str
    preparation: str
    measurement: str
    roles: tuple[tuple[str, str], ...]

    @property
    def sample(self):
        return f"{self.material} {self.sample_form}".strip()

    @property
    def question(self):
        return (f"请核对最近一批 {self.sample}样品，从制备完成到拿到可用数据，"
                "各环节何时发生、由谁负责？有没有因等待或返工而推迟下一步实验？若有，发生在哪一环节？")

    def route(self, phase, *, name, unit, gap="", batch=""):
        if phase not in _PHASES or batch and (not gap or not valid_batch_id(batch)):
            return "", ""
        source, terms = _PHASES[phase]
        target = self.technique if phase == "measurement" else name
        if gap:
            if gap not in _GAP_SEARCH:
                return "", ""
            terms = _GAP_SEARCH[gap]
        return source, " ".join(part for part in (unit, self.sample, target, batch, terms) if part)


def find_experiment_focus(observations, documents, read_text, *, cutoff, document_id="", tasks=()):
    """Join the read original to an author/unit match from this opportunity using exact DOI."""
    read_ids = {doc_id for obs in observations if obs.tool == "read_document" for doc_id in obs.document_ids}
    matched_papers = {paper_identity(item) for obs in observations for item in obs.items
                      if item.doc_type == DocType.PAPER
                      and (item.identifiers or {}).get("doi")
                      and item.identifiers.get("author_affiliation_status") == "matched"
                      and not (cutoff and item.publish_date and item.publish_date > cutoff)}
    originals = [documents[doc_id] for doc_id in read_ids if doc_id in documents]
    bound_ids = {probe["document_id"] for task in tasks if task.card_id == PROBE_CARD
                 and (probe := task.params.get("experiment_probe")) and probe.get("document_id")}
    ranked = []
    for doc in originals:
        if (document_id and doc.document_id != document_id
                or doc.doc_type != DocType.PAPER
                or doc.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}
                or not doc.publish_date or doc.publish_date > cutoff
                or not (doc.identifiers or {}).get("doi")
                or (identity := paper_identity(doc)) not in matched_papers):
            continue
        original = read_text(doc.document_id) or ""
        passages = dict(paper_experiment_passages(original))
        preparation, measurement = passages.get("制备方法"), passages.get("表征方法")
        if not preparation or not measurement or not (material := paper_task_material(doc)):
            continue
        forms = [label for pattern, label in _FORM if pattern.search(doc.title)]
        if not forms:
            preparation_headings = " ".join(re.findall(
                r"【正文节：([^】]*(?:prepar|growth|制备|生长)[^】]*)】", original, re.I))
            forms = [label for pattern, label in _FORM if pattern.search(f"{preparation_headings} {preparation}")]
        sample_form = forms[0] if len(forms) == 1 else ""
        roles = tuple((label, quote) for label, quote in passages.items() if label not in {"制备方法", "表征方法"})
        # Prefer a technique explicitly tied to a collaborator over an unassigned technique.
        technique = next((match[0] for excerpt in (passages.get("协作方", ""), measurement)
                          if (match := _METHOD.search(excerpt))), "")
        focus = ExperimentFocus(doc.document_id, identity, material, sample_form, technique, preparation,
                                measurement, roles)
        rank = (doc.document_id in bound_ids, bool(sample_form), len(roles), doc.publish_date, doc.document_id)
        ranked.append((rank, focus))
    return max(ranked, key=lambda row: row[0])[1] if ranked else None


def _has_material(focus, text):
    formula = r"(?<![A-Za-z0-9])" + r"\s*".join(re.escape(char) for char in focus.material) + r"(?![A-Za-z0-9])"
    return bool(re.search(formula, text, re.I))


def probe_item_state(focus, title, snippet, *, names, unit):
    """Return relevance to the research question, independently of HTTP/tool success."""
    text = util.nfkc(f"{title} {snippet}")
    if _RECRUITMENT.search(title):
        return "irrelevant"
    different_sample = any(label != focus.sample_form and pattern.search(text)
                           for pattern, label in _FORM)
    normalized = util.norm_for_match(text)
    team = any(util.norm_for_match(name) in normalized for name in names if name)
    institution = bool(unit and util.norm_for_match(unit) in normalized)
    material = _has_material(focus, text)
    operating = _OPERATING.search(text)
    if operating and material and (team or institution) and not (focus.sample_form and different_sample):
        return "batch_lead"
    technique = focus.technique and bool(re.search(r"\b" + re.escape(focus.technique) + r"\b", text, re.I))
    if operating and technique and institution and not different_sample:
        return "platform_lead"
    if (team or institution) and not different_sample and _ATTACHMENT_HINT.search(text):
        return "attachment_lead"
    return "irrelevant"


def _batch_scope(focus, line, names):
    if not _has_material(focus, line):
        return False
    forms = [label for pattern, label in _FORM if pattern.search(line)]
    if focus.sample_form and forms != [focus.sample_form]:
        return False
    normalized = util.norm_for_match(line)
    return any(key in normalized for name in names if len(key := util.norm_for_match(name or "")) >= 2)


def _timeline_gap(focus, timeline):
    batch, known = timeline["batch"], timeline["known"]
    if timeline["conflicts"]:
        stages = "、".join(STAGE_LABELS[stage] for stage in timeline["conflicts"])
        return "time_conflict", f"请核对批次 {batch} 的{stages}时间，哪份原始记录准确？"
    if "signoff" not in known and {"measure", "start"}.intersection(known):
        completion = "" if "measure" in known else "何时完成测量？"
        return ("result_return", f"请追查 {focus.sample} 样品批次 {batch}。"
                f"{completion}何时回传可用数据、由谁接收，是否影响后续实验？")
    if "start" not in known:
        return ("measurement_start", f"请核对 {focus.sample} 样品批次 {batch} 的实际上机时间及执行方，"
                "在交样后等待了多久？")
    return "impact", f"请核对批次 {batch} 在得到可用数据后何时调整下一轮实验，有无发生等待或返工？"


def new_timeline_stages(before, after):
    previous = before.get("timeline") or {}
    current = after.get("timeline") or {}
    same_batch = previous.get("batch") == current.get("batch") and previous.get("scope") == current.get("scope")
    old_fields = previous.get("known", {}) if same_batch else {}
    return sorted(set(current.get("known", {})) - old_fields.keys())


def experiment_review(focus, observations, tasks, documents, claims, *, names, unit, cutoff="", read_text=None):
    from .decision.pilot import BOTTLENECK_FACTS

    by_task = {task.task_id: task for task in tasks}
    originals_by_search = {}
    linked_originals = {}
    for obs in observations:
        task = by_task.get(obs.task_id)
        if task and task.tool == "read_document":
            if parent := task.params.get("search_task_id"):
                originals_by_search.setdefault(parent, set()).update(obs.document_ids)
            if parent_doc := task.params.get("lab_parent_id"):
                linked_originals.setdefault(parent_doc, set()).update(obs.document_ids)
    results = []
    returned_documents = set()
    for obs in observations:
        task = by_task.get(obs.task_id)
        if not task or task.card_id != PROBE_CARD or task.tool != "search_records":
            continue
        probe = task.params.get("experiment_probe") or {}
        if probe and (probe.get("document_id") != focus.document_id or probe.get("phase") not in _PHASES):
            continue
        state = "no_match" if obs.status.usable or obs.status is ObsStatus.EMPTY else "unavailable"
        states = [probe_item_state(focus, item.title, item.snippet, names=names, unit=unit)
                  if not (cutoff and item.publish_date and item.publish_date > cutoff) else "irrelevant"
                  for item in obs.items]
        if "batch_lead" in states:
            state = "batch_lead"
        elif "platform_lead" in states:
            state = "platform_lead"
        elif "attachment_lead" in states:
            state = "attachment_lead"
        elif states:
            state = "irrelevant"
        originals = originals_by_search.get(obs.task_id, set())
        original_ids = originals.union(*(linked_originals.get(doc_id, set()) for doc_id in originals))
        returned_documents.update(original_ids)
        results.append({"observation_id": obs.observation_id, "phase": probe.get("phase", "legacy"),
                        "state": state, "tool_status": obs.status.value,
                        "read_document_ids": sorted(original_ids)})
    dated_events = []
    if read_text is not None:
        for doc_id in sorted(returned_documents):
            doc = documents.get(doc_id)
            if (not doc or doc.access_level not in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}
                    or doc.doc_type == DocType.PAPER or (cutoff and doc.publish_date and doc.publish_date > cutoff)
                    or _RECRUITMENT.search(doc.title) or _DOCUMENT_TEMPLATE.search(doc.title)):
                continue
            try:
                original = read_text(doc_id)
            except StoreError:
                continue
            dated_events.extend(read_stage_times(doc_id, original or "", lambda line: _batch_scope(focus, line, names),
                                                cutoff=cutoff))
    timeline = summarize_stage_times(dated_events)
    verified = []
    for claim in claims:
        doc = documents.get(claim.document_id)
        if (claim.status is ClaimStatus.ACCEPTED and claim.support is Support.SUPPORT
                and claim.fact_class in BOTTLENECK_FACTS
                and doc and doc.doc_type != DocType.PAPER and
                probe_item_state(focus, doc.title, claim.quote, names=names, unit=unit) == "batch_lead"):
            verified.append(claim.claim_id)
    attempted = {result["phase"] for result in results}
    # An older broad query does not count as a targeted method or batch probe.
    pending = any(task.card_id == PROBE_CARD and task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING}
                  and task.params.get("experiment_probe") for task in tasks)
    next_phase = next((phase for phase in _PHASES if phase not in attempted), "") if not (verified or pending) else ""
    next_gap, question = _timeline_gap(focus, timeline) if timeline else ("", focus.question)
    hypotheses = (
        "排查制备与返工时，逐批核对出样时间、重做次数和原因。",
        "排查送样与上机时，按批次对齐交样和实际上机时间，确认平台和责任方。",
        "排查结果回传时，核对测完、数据可用和据此调整下一轮参数的时间。",
    )
    return {
        "paper_id": focus.paper_id, "document_id": focus.document_id, "sample": focus.sample,
        "technique": focus.technique, "preparation": focus.preparation, "measurement": focus.measurement,
        "roles": dict(focus.roles), "hypotheses": hypotheses, "observations": results[-2:],
        "verified_claim_ids": verified, "next_phase": next_phase, "next_gap": next_gap, "question": question,
        "timeline": timeline,
    }
