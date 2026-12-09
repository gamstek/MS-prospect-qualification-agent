"""Exercise article passage selection and ReAct rereading without network calls."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import Mock

from mca_harness import domain
from mca_harness.runtime.async_runtime import ModelBudgetExceeded, RunCancelled
from mca_harness.runtime.context import build_reading_context
from mca_harness.runtime.context_budget import ContextBudget, pack_reading_context
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.reading_passages import document_passages, execution_reread_passages

from tests.test_acceptance import AcceptanceBase, NOW


QUESTION = "How were the rapid melt spinning specimens prepared?"
METHOD = "Rapid melt spinning specimens were prepared from the chilled ribbon."
SUPPLEMENT = "The supplementary Table S9 lists ribbon thickness for each specimen."
SHORT_SUPPLEMENT = "The supplementary Table S2 provides the specimen labels."
LONG_PAPER = (
    "【正文节：Introduction】\n"
    + ("The physical mechanisms of solidification have been discussed in earlier studies.\n" * 80)
    + "\n【正文节：Methods / Rapid melt spinning specimen preparation】\n"
    + METHOD + "\n"
    + ("Rapid melt spinning specimen preparation used a calibrated laboratory rig.\n" * 13)
    + "\n\n【正文节：Supplementary materials】\n"
    + SUPPLEMENT + "\n"
    + ("Further documentation for archival records is available in the supplement.\n" * 3)
)


class ArticleReaderTests(AcceptanceBase):
    def _context(self, *texts, doc_type=domain.DocType.PAPER):
        entity, opportunity = self.add_entity()
        documents = {}
        for index, text in enumerate(texts):
            document = self.add_document(
                text=text, title=f"Article {index + 1}", source_id="S39",
                url=f"https://example.com/paper-{index + 1}", doc_type=doc_type,
            )
            documents[document.document_id] = document
        observation = domain.ToolObservation(
            observation_id="TO-ARTICLE-READ", task_id="QT-ARTICLE-READ",
            run_id=self.run.run_id, opportunity_id=opportunity.opportunity_id,
            tool="read_document", status=domain.ObsStatus.OK,
            document_ids=tuple(documents), created_at=NOW,
        )
        ctx = build_reading_context(
            run=self.run, opportunity=opportunity, entity=entity,
            observation=observation, documents=documents,
            texts=dict(zip(documents, texts)), claims=(),
        )
        return replace(ctx, question=QUESTION)

    def _planner(self, *, diversify_passages=True):
        return ReActPlanner(
            self.config, LlmConfig("http://127.0.0.1:1/v1", "", "test"),
            budget=ContextBudget(max_chars=8000, max_document_chars=950),
            diversify_passages=diversify_passages,
        )

    @staticmethod
    def _claim(document_id, quote):
        return {"judgment_key": "DIR-MENTION", "document_id": document_id,
                "fact": "试样经熔体快淬制备。", "quote": quote}

    @staticmethod
    def _lead(document_id, value, quote, kind="supplement"):
        return {"kind": kind, "document_id": document_id, "value": value, "quote": quote}

    def _unread(self, payload, document_id, quote):
        start = LONG_PAPER.index(quote)
        return next(entry["passage_id"] for entry in payload["unread_passages"]
                    if entry["document_id"] == document_id and entry["start"] <= start
                    and entry["end"] >= start + len(quote))

    def test_short_paper_is_sent_in_full(self):
        text = METHOD + "\n\n" + SHORT_SUPPLEMENT
        ctx = self._context(text)
        planner = self._planner()
        payload = pack_reading_context(ctx, planner.context_budget, question=ctx.question)
        entry = payload["documents"][0]
        self.assertEqual(entry["text"], text)
        self.assertFalse(entry["text_truncated"])
        self.assertFalse(payload.get("unread_passages"))

    def test_question_selects_late_method_with_continuous_source_offsets(self):
        ctx = self._context(LONG_PAPER)
        planner = self._planner()
        payload = pack_reading_context(ctx, planner.context_budget, question=ctx.question)
        entry = payload["documents"][0]
        self.assertGreater(LONG_PAPER.index(METHOD), 4000)
        method = next(passage for passage in entry["passages"] if METHOD in passage["text"])
        self.assertEqual(LONG_PAPER[method["start"]:method["end"]], method["text"])
        self.assertIn("Specimen preparation".lower(), method["section"].lower())
        self.assertTrue(entry["text_truncated"])

    def test_execution_reread_uses_missing_paper_fields_and_ignores_reference_text(self):
        original = "First Author performed the measurements. The operator used the testing facility."
        ref = {"document_id": "D1", "start": 0, "end": len(original)}
        unread = [dict(ref, section="References", passage_id="D1-reference"),
                  dict(ref, section="Author Contributions", passage_id="D1-role"),
                  dict(ref, document_id="other", section="Author Contributions", passage_id="other-role")]
        self.assertEqual(execution_reread_passages(unread, lambda _: original,
                         [{"document_id": "D1", "field": "role"}]), ("D1-role",))
        self.assertEqual(execution_reread_passages(unread, lambda _: original,
                         [{"document_id": "D1", "field": "funding"}]), ())

    def test_funding_gap_rereads_retained_acknowledgments(self):
        funding = "This work was financially supported by Grant No. 51823120."
        text = f"{METHOD}\n{funding}"
        start = text.index(funding)
        unread = [{"document_id": "D1", "section": section, "passage_id": passage_id,
                   "start": start, "end": len(text)} for section, passage_id in (
                       ("References", "reference"), ("Acknowledgments", "acknowledgment"))]
        self.assertEqual(execution_reread_passages(unread, lambda _: text,
                         [{"document_id": "D1", "field": "funding"}]), ("acknowledgment",))

    def test_multi_field_read_replaces_repeated_methods_without_extra_passages(self):
        contribution = "Lee is responsible for conducting experiments; Zhou processed the data."
        funding = "This work was financially supported by Grant No. 51823120."
        prompt = QUESTION + " 核对作者贡献、实际执行方及基金资助号。"
        text = ("【正文节：Rapid melt spinning sample preparation】\n" + (METHOD + "\n") * 35
                + "【正文节：Contributions】\n" + contribution + "\n【正文节：Funding】\n" + funding)
        ctx = replace(self._context(text), question=prompt)
        planners = (self._planner(diversify_passages=False), self._planner())
        payloads = []

        def chat(_system, user):
            payloads.append(json.loads(user))
            return {"claims": []}

        for planner in planners:
            planner._chat = chat
            planner.inspect_article(ctx, allow_additional_read=False)
        old, new = (payload["documents"][0]["passages"] for payload in payloads)
        budget = planners[0].context_budget
        self.assertFalse(all(any(quote in span["text"] for span in old) for quote in (contribution, funding)))
        self.assertTrue(all(any(quote in span["text"] for span in new) for quote in (METHOD, contribution, funding)))
        self.assertLessEqual(len(new), len(old))
        self.assertLessEqual(sum(len(span["text"]) for span in new), budget.max_document_chars)
        for span in new:
            self.assertEqual(span["text"], text[span["start"]:span["end"]])

    def test_paper_gap_groups_target_material_and_late_author_row(self):
        affiliation = "署名机构：Sui Lin | Donghai Institute of Technology"
        prep = "Alumina laminates were fabricated by stacking ceramic tape."
        measurement = "Alumina laminates were characterized using optical microscopy."
        zinc_prep = "Zinc films were fabricated by physical vapor deposition."
        zinc_measurement = "Zinc films were characterized using optical microscopy."
        initial = "题名：Coupled experiment on two material systems\n" + "署名机构：Other Author | Institute\n" * 24
        text = (initial + affiliation + "\n"
                + "【正文节：Preparation of zinc films】\n" + zinc_prep + "\n" * 50
                + "【正文节：Characterization of zinc films】\n" + zinc_measurement + "\n" * 50
                + "【正文节：Preparation of alumina laminates】\n" + prep + "\n" * 50
                + "【正文节：Characterization of alumina laminates】\n" + measurement + "\n" * 50)
        ctx = self._context(text)
        ctx = replace(ctx, entity=replace(ctx.entity, aliases=("Sui Lin",)),
                      question="How were alumina laminates prepared and characterized for measurement?")
        budget = ContextBudget(max_chars=6000, max_document_chars=600)
        payload = pack_reading_context(ctx, budget, question=ctx.question)
        chosen = payload["documents"][0]["passages"]
        for quote in (affiliation, prep, measurement):
            self.assertTrue(any(quote in span["text"] for span in chosen))
        self.assertFalse(all(any(quote in span["text"] for span in chosen)
                             for quote in (zinc_prep, zinc_measurement)))
        self.assertLessEqual(sum(len(span["text"]) for span in chosen), budget.max_document_chars)
        for span in chosen:
            self.assertEqual(span["text"], text[span["start"]:span["end"]])

    def test_review_packs_preferred_passages_with_attribution_under_same_limit(self):
        affiliation = "署名机构：Sui Lin | Donghai Institute of Technology"
        measurement = "Laminate deformation was tracked at three loading steps."
        extra = "The instrument maintained a constant room temperature."
        ctx = self._context("题名：Coupled experiment on two material systems\n"
                            + "署名机构：Other Author | Institute\n" * 24 + affiliation + "\n"
                            + "【正文节：Protocol】\n" + measurement + "\n"
                            + "【正文节：Equipment details】\n" + extra + "\n"
                            + "【正文节：Funding references】\n" + "See financial support.\n" * 50)
        ctx = replace(ctx, entity=replace(ctx.entity, aliases=("Sui Lin",)))
        budget = ContextBudget(max_chars=5000, max_document_chars=600)
        document_id = next(iter(ctx.documents))
        original = ctx.text_for(document_id)
        available = document_passages(document_id, original, {}, budget.max_document_chars)
        wanted = [span.passage_id for span in available if span.section in {"Protocol", "Equipment details"}]
        payload = pack_reading_context(ctx, budget, question="核对记录",
                                       preferred_passages=("forged", *wanted))
        chosen = payload["documents"][0]["passages"]
        self.assertTrue(set(wanted).issubset(span["passage_id"] for span in chosen))
        self.assertTrue(any(affiliation in span["text"] for span in chosen))
        self.assertLessEqual(sum(len(span["text"]) for span in chosen), budget.max_document_chars)

    def test_reader_rereads_distinct_requested_passages_to_the_configured_limit(self):
        ctx = self._context(LONG_PAPER)
        document_id = next(iter(ctx.documents))
        planner = self._planner()
        calls = []

        def chat(_system, user):
            payload = json.loads(user)
            calls.append(payload)
            if len(calls) == 1:
                return {"claims": [self._claim(document_id, METHOD)],
                        "read_passages": [self._unread(payload, document_id, SUPPLEMENT), "forged-id"]}
            if len(calls) == 3:
                return {"claims": [], "read_passages": [payload["unread_passages"][0]["passage_id"]]}
            linked = {**self._claim(document_id, SUPPLEMENT), "fact": "熔体快淬试样的厚度列于补充表 S9。",
                      "additional_citations": [{"quote": METHOD, "locator": "方法段"}]}
            return {"claims": [linked], "read_passages": [payload["unread_passages"][0]["passage_id"]],
                    "leads": [self._lead(document_id, "Table S9", SUPPLEMENT)]}

        planner._chat_claims = chat
        result = planner.inspect_article(ctx)
        self.assertEqual(len(calls), 3)
        self.assertTrue(any(SUPPLEMENT in passage["text"]
                            for passage in calls[1]["documents"][0]["passages"]))
        self.assertTrue(any(passage["text"] == LONG_PAPER[passage["start"]:passage["end"]]
                            and METHOD in passage["text"] for passage in calls[1]["prior_passages"]))
        self.assertEqual(result.additional_reads, 2)
        self.assertEqual([claim.quote for claim in result.claims], [METHOD, SUPPLEMENT])
        self.assertEqual([lead["value"] for lead in result.leads], ["Table S9"])
        self.assertIn(self._unread(calls[0], document_id, SUPPLEMENT), result.inspected_passages)
        self.assertEqual(result.impact, "")

    def test_reader_recovers_visible_citation_shape_and_keeps_independent_candidates(self):
        text = METHOD + "\n" + SHORT_SUPPLEMENT
        ctx = self._context(text)
        document_id = next(iter(ctx.documents))
        planner = self._planner()
        recovered = {"judgment_key": " dir-mention ", "fact": "论文记录了制备方法。", "quote": METHOD,
                     "dimension": "direction wording", "fact_class": "unnormalized label", "support": " SUPPORT ",
                     "claim_scope": " UNIT ", "additional_citations": {"quote": SHORT_SUPPLEMENT,
                                                                        "document_id": document_id, "page": 1}}
        unsupported = {**self._claim(document_id, METHOD),
                       "additional_citations": [{"quote": "This text is absent from the original paper."}]}
        other_document = {**self._claim(document_id, METHOD),
                          "additional_citations": [{"quote": SHORT_SUPPLEMENT, "document_id": "wrong-paper"}]}
        planner._chat_claims = lambda _system, _user: {"claims": [unsupported, recovered, other_document]}

        result = planner.inspect_article(ctx, allow_additional_read=False)

        self.assertEqual(len(result.claims), 1)
        proposal, = result.claims
        self.assertEqual(proposal.document_id, document_id)
        self.assertEqual(proposal.judgment_key, "DIR-MENTION")
        self.assertEqual(proposal.support, domain.Support.SUPPORT)
        self.assertEqual(proposal.claim_scope, "unit")
        self.assertEqual(proposal.locator, "正文字符 1")
        self.assertEqual(proposal.additional_citations, (
            domain.CitationExcerpt(SHORT_SUPPLEMENT, f"正文字符 {text.index(SHORT_SUPPLEMENT) + 1}"),))
        self.assertEqual(dict(result.claim_rejections), {
            "additional_quote_not_visible": 1, "additional_citation_wrong_document": 1,
        })
        self.assertEqual(planner.last_error, "")

    def test_directed_web_and_pdf_read_keep_exact_cross_passage_evidence(self):
        technique = "工程编号 MC-2409，现场校准采用同轴见证程序。"
        role = "工程编号 MC-2409，使用部门为西区检测中心。"
        pages = ["【正文节：部门沿革】\n" + "本部历史资料供存档查询。\n" * 200,
                 "【正文节：现场校准】\n" + technique + "\n" + "现场校准记录执行顺序与操作事项。\n" * 65,
                 "【正文节：移交附表】\n" + role + "\n" + "原件附表仅列分工。\n" * 10]
        source = "".join(pages)
        for pdf in (False, True):
            with self.subTest(pdf=pdf):
                ctx = replace(self._context(source, doc_type=domain.DocType.PROCUREMENT_NOTICE),
                              question="原件如何描述现场校准程序？")
                document_id, document = next(iter(ctx.documents.items()))
                planner = self._planner()
                if pdf:
                    start = 0
                    ranges = []
                    for page in pages:
                        end = start + len(page)
                        ranges.append((start, end))
                        start = end
                    document.identifiers["pdf_page_ranges"] = ranges
                else:
                    document.identifiers["html_body_scope"] = "article"
                calls = []

                def chat(system, user):
                    self.assertIn("招标规格、拟建条件、报价、验收和运行", system)
                    payload = json.loads(user)
                    calls.append(payload)
                    if len(calls) == 1:
                        self.assertTrue(any(technique in span["text"] for span in payload["documents"][0]["passages"]))
                        start = source.index(role)
                        unread = next(e for e in payload["unread_passages"]
                                      if e["start"] <= start and e["end"] >= start + len(role))
                        if pdf:
                            self.assertEqual(unread["pdf_page"], 3)
                        return {"claims": [self._claim(document_id, role)],
                                "read_passages": [unread["passage_id"], "unregistered"],
                                "retain_quotes": [{"document_id": document_id, "quote": technique}],
                                "missing_fields": [{"document_id": document_id, "field": "role", "reason": "使用单位待核"}]}
                    self.assertTrue(any(role in span["text"] for span in payload["documents"][0]["passages"]))
                    self.assertTrue(any(technique in span["text"] for span in payload["prior_passages"]))
                    retained = payload["prior_passages"][0]
                    self.assertEqual(retained["text"], source[retained["start"]:retained["end"]])
                    if pdf:
                        self.assertEqual(retained["pdf_page"], 2)
                    valid = {**self._claim(document_id, role), "fact": "工程使用单位为西区检测中心。",
                             "locator": "第 3 页" if pdf else "移交附表",
                             "additional_citations": [{"quote": technique, "locator": "第 2 页" if pdf else "现场校准"}]}
                    return {"claims": [valid], "read_passages": ["unregistered"],
                            "missing_fields": [{"document_id": document_id, "field": "funding", "reason": "原件未显示金额"},
                                               {"document_id": "forged", "field": "role", "reason": "伪造出处"}]}

                planner._chat_claims = chat
                result = planner.inspect_document(ctx)
                self.assertEqual(len(calls), 2)
                self.assertEqual(result.additional_reads, 1)
                self.assertEqual(len(result.claims), 1)
                self.assertEqual(result.claims[0].additional_citations[0].quote, technique)
                self.assertEqual([gap["field"] for gap in result.missing_fields], ["funding"])

    def test_leads_require_visible_quote_on_matching_paper(self):
        ctx = self._context(LONG_PAPER, SHORT_SUPPLEMENT)
        first_id, second_id = ctx.documents
        planner = self._planner()
        valid = self._lead(second_id, "Table S2", SHORT_SUPPLEMENT)
        for invalid in (
            self._lead(first_id, "Table S2", SHORT_SUPPLEMENT),
            self._lead(first_id, "Table S9", SUPPLEMENT),
            self._lead(second_id, "Table S1", "The supplementary Table S1 lists fictional data."),
            self._lead(second_id, "Table S3", SHORT_SUPPLEMENT),
        ):
            with self.subTest(invalid=invalid):
                planner._chat_claims = lambda _system, _user: {"claims": [], "leads": [valid, invalid]}
                result = planner.inspect_article(ctx, allow_additional_read=False)
                self.assertEqual([(lead["document_id"], lead["value"]) for lead in result.leads],
                                 [(second_id, "Table S2")])

    def test_publisher_supporting_information_label_reaches_followup(self):
        source = "Experimental procedures and additional figures are in the Supporting Information."
        ctx = self._context(source)
        document_id = next(iter(ctx.documents))
        planner = self._planner()
        planner._chat_claims = lambda _system, _user: {
            "claims": [], "leads": [self._lead(document_id, "Supporting Information", source)]}
        result = planner.inspect_article(ctx, allow_additional_read=False)
        self.assertEqual([lead["value"] for lead in result.leads], ["Supporting Information"])

    def test_equipment_lab_and_test_method_leads_keep_original_location(self):
        equipment = "The specimens were loaded using an electronic universal testing machine (model UT-300)."
        testing = "Bond strength was measured by pull-off testing at the Materials Testing Centre."
        text = equipment + "\n" + testing
        ctx = self._context(text)
        document_id = next(iter(ctx.documents))
        planner = self._planner()
        leads = [
            self._lead(document_id, "electronic universal testing machine", equipment, "instrument_name"),
            self._lead(document_id, "UT-300", equipment, "instrument_model"),
            self._lead(document_id, "Materials Testing Centre", testing, "testing_lab"),
            self._lead(document_id, "pull-off testing", testing, "test_method"),
        ]
        planner._chat_claims = lambda _system, _user: {"claims": [], "leads": leads}
        result = planner.inspect_article(ctx, allow_additional_read=False)
        self.assertEqual(result.claims, ())
        self.assertEqual(len(result.leads), 4)
        for received, submitted in zip(result.leads, leads):
            self.assertEqual(received, {**submitted, "section": "已获正文",
                                        "locator": f"正文字符 {text.index(submitted['quote']) + 1}"})

    def test_leads_discard_affiliation_units_and_forged_quote(self):
        affiliation = "Ling Zhao, School of Mechanics, North City University."
        measured = "The specimens were loaded using an electronic universal testing machine at 0.5 mm/min."
        funding = "This work was supported by grant number GJ-2024."
        ctx = self._context("\n".join((affiliation, measured, funding)))
        document_id = next(iter(ctx.documents))
        leads = [
            self._lead(document_id, "North City University", affiliation, "testing_lab"),
            self._lead(document_id, "0.5 mm/min", measured, "instrument_model"),
            self._lead(document_id, "pull-off testing", "Bond strength was measured by pull-off testing.",
                       "test_method"),
            self._lead(document_id, "GJ-2024", funding, "project_number"),
        ]
        planner = self._planner()
        planner._chat_claims = lambda _system, _user: {"claims": [], "leads": leads}
        result = planner.inspect_article(ctx, allow_additional_read=False)
        self.assertEqual([lead["value"] for lead in result.leads], ["GJ-2024"])

    def test_numerical_experiment_does_not_generate_a_physical_testing_lead(self):
        quote = "Virtual pull-off tests were conducted using finite elements."
        ctx = self._context(quote)
        document_id = next(iter(ctx.documents))
        lead = self._lead(document_id, "pull-off tests", quote, "test_method")
        planner = self._planner()
        planner._chat_claims = lambda _system, _user: {"claims": [], "leads": [lead]}
        result = planner.inspect_article(ctx, allow_additional_read=False)
        self.assertEqual(result.leads, ())

    def test_funding_lead_recovers_exact_wrapped_acknowledgment_in_visible_original(self):
        funding = "ThisworkwasfinanciallysupportedbytheExampleScienceFoundation(No.41823098and4\n1823100)."
        ctx = self._context(f"Acknowledgments\n{funding}\nAuthor contributions\nAuthors contributed.")
        document_id = next(iter(ctx.documents))
        planner = self._planner()
        model_quote = funding.replace("\n", "")
        leads = [self._lead(document_id, "41823100", model_quote, "project_number"),
                 self._lead(document_id, "41823101", model_quote, "project_number"),
                 self._lead(document_id, "41823098", "Grant number 41823098 went to Dr Lee.", "project_number")]
        planner._chat_claims = lambda _system, _user: {"claims": [], "leads": leads}

        result = planner.inspect_article(ctx, allow_additional_read=False)

        self.assertEqual(result.claims, ())
        self.assertEqual([lead["value"] for lead in result.leads], ["41823100"])
        self.assertEqual(result.leads[0]["quote"], funding)

    def test_budget_exhaustion_keeps_first_pass_claims(self):
        ctx = self._context(LONG_PAPER)
        document_id = next(iter(ctx.documents))
        planner = self._planner()
        calls = []

        def chat(_system, user):
            calls.append(user)
            if len(calls) > 1:
                raise ModelBudgetExceeded(1, 1)
            return {"claims": [self._claim(document_id, METHOD)],
                    "read_passages": [self._unread(json.loads(user), document_id, SUPPLEMENT)]}

        planner._chat_claims = chat
        result = planner.inspect_article(ctx)
        self.assertEqual(len(calls), 2)
        self.assertEqual([claim.quote for claim in result.claims], [METHOD])
        self.assertEqual(result.impact, "supplement_budget")
        self.assertEqual(result.additional_reads, 0)

    def test_first_pass_falls_back_to_rules(self):
        ctx = self._context(METHOD)
        document_id = next(iter(ctx.documents))
        raw_marker = "private-response-body"
        raw_summary = "核对制样原文。" * 35 + " sk-abcdef123456 摘要末尾。"
        fallback_claim = domain.ClaimProposal.from_dict({**self._claim(document_id, METHOD), "locator": "正文"})
        for failure in ("context", "exception", "invalid"):
            with self.subTest(failure=failure):
                planner = self._planner()
                planner.fallback.propose_claims = Mock(return_value=[fallback_claim])
                planner._chat_claims = Mock(return_value={
                    "claims": "invalid", "decision_summary": raw_summary, "raw": raw_marker,
                })
                if failure == "context":
                    planner.context_budget = replace(planner.context_budget, max_chars=1)
                elif failure == "exception":
                    planner._chat_claims.side_effect = RuntimeError(raw_marker)

                result = planner.inspect_article(ctx)
                planner.fallback.propose_claims.assert_called_once_with(ctx)
                self.assertEqual(planner._chat_claims.call_count, int(failure != "context"))
                self.assertEqual(result.impact, "rules_reading")
                self.assertEqual(result.claims, (fallback_claim,))
                self.assertEqual(result.missing_fields, ())
                self.assertNotIn(raw_marker, planner.last_error)
                self.assertNotIn(raw_marker, result.decision_summary)
                if failure == "invalid":
                    self.assertEqual(result.decision_summary, raw_summary.replace("sk-abcdef123456", "[已遮蔽]"))

    def test_failed_supplement_keeps_first_pass_summary_and_gaps(self):
        ctx = self._context(LONG_PAPER, doc_type=domain.DocType.PROCUREMENT_NOTICE)
        document_id = next(iter(ctx.documents))
        first_gap = {"document_id": document_id, "field": "role", "reason": "原文未列承担方"}
        for failure in ("exception", "invalid", "cancelled"):
            with self.subTest(failure=failure):
                planner = self._planner()
                planner.fallback.propose_claims = Mock()

                def chat(_system, user):
                    payload = json.loads(user)
                    if not payload.get("prior_passages"):
                        return {"claims": [self._claim(document_id, METHOD)],
                                "read_passages": [self._unread(payload, document_id, SUPPLEMENT)],
                                "decision_summary": "已核对方法段。", "missing_fields": [first_gap]}
                    if failure == "exception":
                        raise RuntimeError("private-response-body")
                    if failure == "cancelled":
                        raise RunCancelled()
                    return {"claims": [self._claim(document_id, "Not in the original.")],
                            "decision_summary": "无效补读摘要。", "missing_fields": []}

                planner._chat_claims = Mock(side_effect=chat)
                if failure == "cancelled":
                    with self.assertRaises(RunCancelled):
                        planner.inspect_document(ctx)
                    planner.fallback.propose_claims.assert_not_called()
                    self.assertEqual(planner._chat_claims.call_count, 2)
                    continue
                result = planner.inspect_document(ctx)
                planner.fallback.propose_claims.assert_not_called()
                self.assertEqual(planner._chat_claims.call_count, 2)
                self.assertEqual(result.impact, "kept_first_read")
                self.assertEqual([claim.quote for claim in result.claims], [METHOD])
                self.assertEqual(result.decision_summary, "已核对方法段。")
                self.assertEqual(result.missing_fields, (first_gap,))
                self.assertNotIn("private-response-body", planner.last_error)

    def test_empty_claims_are_not_a_reading_failure(self):
        ctx = self._context(METHOD)
        planner = self._planner()
        planner.fallback.propose_claims = Mock()
        planner._chat_claims = Mock(return_value={"claims": [], "decision_summary": "已读原文，证据不足。"})
        result = planner.inspect_article(ctx)
        planner.fallback.propose_claims.assert_not_called()
        self.assertEqual(result.impact, "")
        self.assertEqual(result.claims, ())
        self.assertEqual(result.decision_summary, "已读原文，证据不足。")
        self.assertEqual(planner.last_error, "")

    def test_first_pass_budget_and_cancellation_propagate(self):
        ctx = self._context(METHOD)
        for error in (ModelBudgetExceeded(1, 1), RunCancelled()):
            with self.subTest(error=type(error).__name__):
                planner = self._planner()
                planner._chat_claims = Mock(side_effect=error)
                planner.fallback.propose_claims = Mock()
                with self.assertRaises(type(error)):
                    planner.inspect_article(ctx)
                planner.fallback.propose_claims.assert_not_called()
