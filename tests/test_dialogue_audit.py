import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shortdrama.media import dialogue_audit as audit
from shortdrama.core import production as media
from shortdrama.core import workflow as core


class DialogueComparisonTests(unittest.TestCase):
    def spec(self, text):
        lines,names = audit.parse_script(text)
        return {"lines":lines,"names":names,"scope_ms":None}

    def segments(self, lines):
        segments = []
        for start,end,text in lines:
            segments.append({"start":start,"end":end,"text":text,
                             "words":[{"start":start,"end":end,"text":text}]})
        return audit.units(segments,[0,8000])

    def test_script_is_the_reference_and_missing_lines_have_only_a_listen_window(self):
        spec = self.spec("## [2] 门口\n出场：林青、陈伯\n△ 关门。\n**林青**　陈伯进门。等等！\n"
                         "陈伯：你来了。\n分镜节拍：1 关门\n## 改编依据\n林青：不是台词。")
        self.assertEqual([l["text"] for l in spec["lines"]],["陈伯进门。","等等！","你来了。"])
        words = self.segments([(1,2,"陈博进门"),(4,5,"你来啦")])
        cues,rows = audit.compare(spec,words,6000,[0,6000])
        self.assertEqual([c["start_ms"] for c in cues],[1000,4000])
        self.assertEqual(rows[0]["names"],["陈伯"])
        self.assertEqual(rows[0]["flags"],["wrong_words","name_mismatch"])
        self.assertEqual(rows[1]["flags"],["missing_line"])
        self.assertIsNone(rows[1]["time_ms"])
        self.assertEqual(rows[1]["listen_ms"],[1500,4500])
        self.assertEqual(rows[2]["flags"],["wrong_words"])
        self.assertNotIn("等等",audit.srt(cues))

    def test_word_clock_splits_a_merged_asr_segment_and_keeps_repeats(self):
        spec = self.spec("小二：请进！请进！")
        segment={"text":"请进请进","start":1,"end":2.4,"words":[
            {"text":"请","start":1,"end":1.2},{"text":"进","start":1.2,"end":1.4},
            {"text":"请","start":1.8,"end":2},{"text":"进","start":2,"end":2.4}]}
        cues,rows = audit.compare(spec,audit.units([segment],[0,3000]),3000,[0,3000])
        self.assertEqual([r["time_ms"] for r in rows],[[1000,1400],[1800,2400]])
        self.assertTrue(all(not r["flags"] for r in rows))
        segment["words"]=[]
        cues,rows = audit.compare(spec,audit.units([segment],[0,3000]),3000,[0,3000])
        self.assertEqual(len(cues),1)
        self.assertEqual(cues[0]["timing"],"segment")
        self.assertEqual(rows[0]["flags"],["shared_timecode"])

    def test_extra_line_and_full_name_replacement(self):
        spec = self.spec("出场：林青\n甲：到了。林青！走吧。")
        words = self.segments([(0,.4,"到了"),(1,1.3,"林清"),(2,2.6,"走吧"),(3,3.3,"等一下")])
        _,rows=audit.compare(spec,words,5000,[0,5000])
        self.assertEqual(rows[1]["names"],["林青"])
        self.assertEqual(rows[1]["heard"],"林清")
        self.assertEqual(rows[-1]["flags"],["extra_line"])

    def test_scoped_word_times_are_on_the_master_and_context_is_excluded(self):
        spec = self.spec("甲：进去。")
        spec["scope_ms"] = [10500,11100]
        words = audit.units([{"text":w,"start":a,"end":b,"words":[]} for a,b,w in
                             [(.3,.8,"前句"),(1.05,1.48,"进去"),(1.7,2.05,"后句")]], [9500,12100])
        cues, rows = audit.compare(spec,words,15000,[9500,12100])
        self.assertEqual([r["text"] for r in cues],["进去"])
        self.assertEqual(rows[0]["time_ms"],[10550,10980])
        self.assertFalse(rows[0]["flags"])

    def test_asr_job_cannot_publish_if_candidate_changes_while_recognizing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            script=folder/"script.md"
            video=folder/"master.mp4"
            script.write_text("甲：你好。")
            video.write_bytes(b"first candidate")
            lines,names=audit.parse_script(script.read_text())
            spec=audit.specification("E01",{"video":str(video),"video_sha256":core.sha256(video)},script,lines,names,"small")
            def change(*_):
                video.write_bytes(b"new candidate")
                return 3000,[0,3000],[],"test"
            with patch("shortdrama.media.dialogue_audit.extract",side_effect=change):
                with self.assertRaisesRegex(core.WorkflowError,"removed or changed"):
                    audit.audit(folder,spec)
            self.assertEqual(list(folder.rglob("receipt.json")),[])

    def test_review_requires_listening_and_checked_subtitles_keep_raw_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            script=folder/"script.md"
            script.write_text("甲：林青进门！\n乙：先放下。")
            video=folder/"master.mp4"
            video.write_bytes(b"cut")
            lines,names=audit.parse_script(script.read_text())
            spec=audit.specification("E01",{"video":str(video),"video_sha256":core.sha256(video)},script,lines,names+["林青"],"small")
            seg=[{"text":"林清进门","start":1,"end":2,"words":[]}]
            with patch("shortdrama.media.dialogue_audit.extract",return_value=(4500,[0,4500],seg,"test")) as run:
                stamp=audit.audit(folder,spec)
                self.assertEqual(audit.audit(folder,spec),stamp)
                self.assertEqual(run.call_count,1)
            raw=Path(stamp["subtitles"]["file"]).read_text()
            self.assertIn("林清",raw)
            with self.assertRaisesRegex(core.WorkflowError,"flagged dialogue"):
                audit.review(stamp,{},"pass")
            items=[{"id":"L001","decision":"correct_caption","evidence":"回听是林青","cues":[
                      {"start_ms":1000,"end_ms":2000,"text":"林青进门！"}]},
                   {"id":"L002","decision":"correct_caption","evidence":"现场回听第二句，识别遗漏","cues":[
                      {"start_ms":2800,"end_ms":3400,"text":"先放下。"}]}]
            data={"dialogue_review":{"report_sha256":stamp["report"]["sha256"],"items":items}}
            incomplete=copy.deepcopy(data)
            incomplete["dialogue_review"]["items"].pop()
            with self.assertRaisesRegex(core.WorkflowError,"Unresolved"):
                audit.review(stamp,incomplete,"pass")
            bad=copy.deepcopy(data)
            bad["dialogue_review"]["items"][1]=dict(id="L002",decision="revise_audio",evidence="实片确实漏说")
            with self.assertRaisesRegex(core.WorkflowError,"audio defect"):
                audit.review(stamp,bad,"pass")
            details,_=audit.review(stamp,data,"pass")
            checked=Path(details["subtitles"]["file"]).read_text()
            self.assertIn("00:00:02,800 --> 00:00:03,400",checked)
            self.assertIn("林青进门",checked)
            self.assertEqual(Path(stamp["subtitles"]["file"]).read_text(),raw)
