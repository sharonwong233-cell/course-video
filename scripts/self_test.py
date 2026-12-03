"""Offline behavior checks using tiny, synthetic teaching-video fixtures."""
from copy import deepcopy
from pathlib import Path
import shutil
import subprocess
import tempfile

import course_pipeline as cp


def rejected(call):
    try:
        call()
    except ValueError:
        return
    raise AssertionError('Expected operation to be rejected')


def main():
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise SystemExit('Requires FFmpeg and FFprobe')
    with tempfile.TemporaryDirectory(prefix='course-video-test-') as td:
        root = Path(td)
        sources, outputs = root/'sources', root/'outputs'
        sources.mkdir(); outputs.mkdir()
        a, b = sources/'a.mp4', sources/'b.mp4'
        for path, size, fps, rate, channels in [(a, '160x90', 25, 44100, 1), (b, '90x160', 30, 48000, 2)]:
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                f'testsrc2=s={size}:r={fps}:d=2', '-f', 'lavfi', '-i',
                f'sine=frequency=440:sample_rate={rate}:duration=2', '-ac', str(channels),
                '-c:v', 'libx264', '-c:a', 'aac', '-t', '2', str(path)], check=True)
        plan = dict(schedule_name='测试课表', date='2026-12-03', output_parent=str(outputs),
                    source_roots=[str(sources)], lesson_seconds=2, fps=25, encoder='libx264',
                    topics=[dict(course_index=1, topic_index=1, course='基础知识', content='图像/语音', hours=2)],
                    lessons=[dict(slot=1, clips=[dict(path=str(a), **{'in': 0, 'out': 1}), dict(path=str(b), **{'in': 0, 'out': 1})]),
                             dict(slot=2, clips=[dict(path=str(a), **{'in': 1, 'out': 2}), dict(path=str(b), **{'in': 1, 'out': 2})])])
        bad = deepcopy(plan); bad['lessons'][1]['clips'][0]['in'] = 0; bad['lessons'][1]['clips'][0]['out'] = 1
        rejected(lambda: cp.check_plan(bad))
        bad = deepcopy(plan); bad['lessons'][0]['clips'][0]['out'] = .5
        rejected(lambda: cp.check_plan(bad))
        work = outputs/'.course-video-test'
        first = cp.run(plan, work)
        assert first['status'] == 'complete'
        second = cp.run(plan, work)
        assert second['status'] == 'complete'
        final = Path(first['final'])
        assert len(list(final.glob('*.mp4'))) == 2
        for file in final.iterdir():
            media = cp.probe(file)
            assert media['audio']['channels'] == 2 and cp.frame_count(file) == 50
        note = work/'user-added.txt'; note.write_text('user content')
        rejected(lambda: cp.cleanup(work)); assert note.exists()
        note.unlink()
        original = a.read_bytes(); a.write_bytes(original+b'changed-source')
        rejected(lambda: cp.run(plan, work))
        a.write_bytes(original)
        cp.cleanup(work)
        assert not work.exists() and a.exists() and b.exists()
        # A same-named existing file is not a verified completed lesson.
        other = deepcopy(plan); other['output_parent'] = str(outputs/'partial')
        other['lessons'] = other['lessons'][:1]
        names, folder, _, _ = cp.check_plan(other)
        folder.mkdir(parents=True)
        shutil.copy2(a, folder/names[2])
        rejected(lambda: cp.run(other, outputs/'partial'/'.course-video-test'))
        assert a.exists() and (folder/names[2]).exists()
        print('PASS: mixed-media render, timing/frames, resume, source-change rejection, '
              'user-file cleanup guard, original preservation, and existing-file validation')


if __name__ == '__main__':
    main()
