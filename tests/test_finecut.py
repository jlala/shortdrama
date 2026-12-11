from pathlib import Path
import subprocess
import tempfile
import unittest

from shortdrama.media import finecut as cut
from shortdrama.core import production as media
from shortdrama.core import workflow as core


class TimelineMediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        try:
            self.ffmpeg = media.tool("ffmpeg")
            media.tool("ffprobe")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        self.rough = {"episode_id":"E01","fps":24,"video":{"width":64,"height":96}}

    def test_presentation_clock_reorders_vfr_and_repeats_single_frames(self):
        source = self.dir/"take.mp4"
        media.execute([self.ffmpeg, "-v","error","-f","lavfi","-i","color=black:r=24:s=64x96:d=0.25",
                       "-vf","drawbox=color=red:t=fill:enable='eq(n,1)',drawbox=color=blue:t=fill:enable='eq(n,2)',"
                             "setpts='if(lt(N,2),N,N+1)/(24*TB)'","-fps_mode","vfr","-c:v","libx264",str(source)])
        bank = {"take":{"file":str(source),"kind":"video","tracks":["video"],"sha256":core.sha256(source),"frames":[1,4]}}
        spans = [[2,3],[1,2],[2,3]]
        cuts, used = cut.plan({"episode_id":"E01","cuts":[{"video":{"source":"take","frames":span},"audio":"silence"}
                                                           for span in spans]},bank,self.rough)
        info = cut.compose(self.dir,cuts,used,self.rough)
        self.assertEqual([r["output_frames"] for r in cuts], [[0,1],[1,3],[3,4]])
        self.assertEqual(info["video_frames"],4)
        raw = subprocess.check_output([self.ffmpeg,"-v","error","-i",str(self.dir/"video.mp4"),"-map","0:v:0",
                                       "-vf","scale=1:1,format=rgb24","-f","rawvideo","-"])
        self.assertEqual([raw[i]>raw[i+2] for i in range(0,len(raw),3)],[False,True,True,False])

    def test_narration_samples_and_still_ranges(self):
        still = self.dir/"still.png"
        media.execute([self.ffmpeg,"-v","error","-f","lavfi","-i","color=white:s=48x48","-frames:v","1",
                       "-update","1",str(still)])
        audio = self.dir/"voice.wav"
        media.execute([self.ffmpeg,"-v","error","-f","lavfi","-i","sine=frequency=700:sample_rate=44100:duration=1",
                       str(audio)])
        rate, count = cut.audio_clock(audio)
        bank = {"still":{"file":str(still),"kind":"image","tracks":["video"],"sha256":core.sha256(still),"frames":[0,24]},
                "voice":{"file":str(audio),"kind":"audio","tracks":["audio"],"sha256":core.sha256(audio),
                         "samples":[0,count],"rate":rate}}
        audio_ref = {"source":"voice","samples":[11025,33075]}
        timeline = {"episode_id":"E01","cuts":[{"video":{"source":"still","frames":[4,16]},"audio":audio_ref}]}
        cuts, used = cut.plan(timeline,bank,self.rough)
        info = cut.compose(self.dir,cuts,used,self.rough)
        self.assertEqual((info["video_frames"],cuts[0]["source_audio_samples_48k"]),(12,[12000,36000]))
        audio_ref["samples"] = [0,11025]
        with self.assertRaisesRegex(core.WorkflowError,"differ in duration"):
            cut.plan(timeline,bank,self.rough)

    def test_picture_plan_requires_every_current_shot_and_rejects_an_old_primary_revision(self):
        episode = {
            "shots": [{"shot_id": "A", "revision": "v02"}, {"shot_id": "A", "revision": "v01"},
                      {"shot_id": "B", "revision": "v01"}],
            "edit_order": ["A@v02", "B@v01"],
        }
        used = {key: {"shot": key, "tracks": ["video", "audio"]}
                for key in ("A@v01", "A@v02", "B@v01")}
        cuts = [{"video": {"source": key}} for key in ("A@v02", "B@v01", "A@v02")]
        cut.check_picture_plan(cuts, used, episode)
        with self.assertRaisesRegex(core.WorkflowError, "Missing picture cuts.*B@v01"):
            cut.check_picture_plan(cuts[:1], used, episode)
        with self.assertRaisesRegex(core.WorkflowError, "A@v01.*outside edit_order"):
            cut.check_picture_plan([{"video": {"source": "A@v01"}}, cuts[1]], used, episode)
