"""Deterministic helpers for the course-video skill. Python 3.10+, FFmpeg/FFprobe."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
import zipfile

MEDIA = {'.mp4', '.mkv', '.mov', '.avi', '.webm', '.m4v', '.ts'}
TRANS = str.maketrans({'/': '／', '\\': '＼', ':': '：', '*': '＊', '?': '？',
                      '"': '＂', '<': '＜', '>': '＞', '|': '｜'})


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


def safe_name(text):
    text = re.sub(r'[\x00-\x1f]', '', str(text)).translate(TRANS).strip(' .')
    if not text:
        raise ValueError('文件名不能为空')
    return text


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def probe(path):
    proc = subprocess.run(['ffprobe', '-v', 'error', '-show_format', '-show_streams',
                           '-of', 'json', str(path)], capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=90)
    if proc.returncode:
        raise ValueError(f'无法读取视频：{path}\n{proc.stderr[-800:]}')
    data = json.loads(proc.stdout)
    duration = float(data.get('format', {}).get('duration', 0))
    video = next((s for s in data['streams'] if s['codec_type'] == 'video'), None)
    audio = next((s for s in data['streams'] if s['codec_type'] == 'audio'), None)
    if not video or not audio or not math.isfinite(duration) or duration <= 0:
        raise ValueError(f'缺少有效时长、视频或音频轨：{path}')
    return dict(path=str(Path(path).resolve()), seconds=duration,
                bytes=Path(path).stat().st_size, video=video, audio=audio)


def extract_docx(path):
    ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
    with zipfile.ZipFile(path) as z:
        tree = ET.fromstring(z.read('word/document.xml'))
    topics, counts, course_ids = [], {}, {}
    current = ''
    course_col = content_col = None
    for row in tree.findall('.//w:tr', ns):
        cells = [''.join(t.text or '' for t in cell.findall('.//w:t', ns)).strip()
                 for cell in row.findall('w:tc', ns)]
        compact = [re.sub(r'\s+', '', x) for x in cells]
        if any(x in {'培训课程', '课程名称'} for x in compact):
            course_col = next(i for i, x in enumerate(compact) if x in {'培训课程', '课程名称'})
            content_col = next((i for i, x in enumerate(compact)
                                if x in {'具体内容', '教学内容', '课程内容'}), None)
            continue
        if course_col is None or content_col is None or len(cells) <= max(course_col, content_col):
            continue
        if compact[course_col]:
            current = compact[course_col]
        text = re.sub(r'\s+', ' ', cells[content_col]).strip()
        matches = re.findall(r'[（(]\s*(\d+)\s*(?:学时|课时)\s*[）)]', text)
        if not matches:
            if text:
                raise ValueError(f'内容行未找到明确“（N学时）”，请人工核对：{text}')
            continue
        if len(matches) != 1 or not current or int(matches[0]) < 1:
            raise ValueError(f'无法唯一确定课程/学时：{text}')
        course_ids.setdefault(current, len(course_ids) + 1)
        counts[current] = counts.get(current, 0) + 1
        content = re.sub(r'[（(]\s*\d+\s*(?:学时|课时)\s*[）)]', '', text).strip().rstrip('。；;')
        topics.append(dict(course_index=course_ids[current], topic_index=counts[current],
                           course=current, content=content, hours=int(matches[0])))
    if not topics:
        raise ValueError('没有识别到课表主题；请用对应文档读取能力整理，不要猜测')
    return dict(schedule_name=Path(path).stem, lesson_seconds=2700, fps=25,
                encoder='auto', source_roots=[], topics=topics, lessons=[])


def inventory(source, exclude):
    source = Path(source).resolve()
    if not source.exists():
        raise ValueError(f'素材路径不存在：{source}')
    excluded = [Path(p).resolve() for p in exclude]
    paths = [source] if source.is_file() else sorted(source.rglob('*'))
    rows, errors, sizes = [], [], {}
    for path in paths:
        if not path.is_file() or path.suffix.lower() not in MEDIA:
            continue
        resolved = path.resolve()
        if any(resolved.is_relative_to(p) for p in excluded):
            continue
        try:
            item = probe(resolved)
            rows.append(item)
            sizes.setdefault(item['bytes'], []).append(item)
            print(f'[盘点] {path.name} {item["seconds"]:.2f}s', flush=True)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            errors.append(dict(path=str(path), error=str(exc)))
    for group in sizes.values():
        if len(group) > 1:
            for item in group:
                item['sha256'] = digest(item['path'])
    return dict(files=rows, errors=errors)


def expected_names(plan):
    result, index = {}, 1
    keys = set()
    for topic in plan['topics']:
        if not isinstance(topic.get('course'), str) or not isinstance(topic.get('content'), str):
            raise ValueError('课表课程和具体内容须为文本')
        a, b = int(topic['course_index']), int(topic['topic_index'])
        hours = topic['hours']
        if a < 1 or b < 1 or (a, b) in keys or type(hours) is not int or hours < 1:
            raise ValueError('课程层级、主题编号或学时无效')
        keys.add((a, b))
        title = f'{a}-{b} {safe_name(topic["course"])}-{safe_name(topic["content"].rstrip("。；;"))}'
        for _ in range(hours):
            result[index] = f'{title} {index:03d}.mp4'
            index += 1
    if not result:
        raise ValueError('课表为空')
    return result


def check_plan(plan):
    names = expected_names(plan)
    day = plan.get('date', '')
    from datetime import date
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        raise ValueError('date须为YYYY-MM-DD格式')
    date.fromisoformat(day)
    parent = Path(plan['output_parent'])
    roots = [Path(p).resolve() for p in plan.get('source_roots', [])]
    if not parent.is_absolute() or not roots:
        raise ValueError('output_parent须为绝对路径，source_roots不能为空')
    seconds, fps = float(plan.get('lesson_seconds', 2700)), plan.get('fps', 25)
    if not math.isfinite(seconds) or seconds <= 0 or type(fps) is not int or not 1 <= fps <= 60 or abs(seconds * fps - round(seconds * fps)) > 1e-5:
        raise ValueError('时长与帧率必须能形成正整数目标帧数，帧率范围1—60')
    final = parent.resolve() / safe_name(f'{day}-{plan["schedule_name"]}')
    if final.is_symlink() or getattr(final.lstat() if final.exists() else None, 'st_file_attributes', 0) & 0x400:
        raise ValueError('交付目录不能是链接或重解析点')
    for name in names.values():
        if len(name) > 240 or (os.name == 'nt' and len(str(final / name)) >= 260):
            raise ValueError(f'路径过长，请缩短输出父目录或与用户核对命名：{name}')
    cache, by_size, seen, used = {}, {}, set(), {}
    for lesson in plan['lessons']:
        slot = lesson['slot']
        if type(slot) is not int or slot not in names or slot in seen:
            raise ValueError(f'课时编号无效或重复：{slot}')
        seen.add(slot)
        if not lesson.get('clips'):
            raise ValueError(f'第{slot}课没有片段')
        total = 0
        for clip in lesson['clips']:
            path = Path(clip['path']).resolve()
            if not Path(clip['path']).is_absolute() or not any(path.is_relative_to(r) for r in roots):
                raise ValueError(f'素材须使用source_roots内的绝对路径：{path}')
            if path.is_relative_to(final):
                raise ValueError('不能把最终交付视频作为原素材')
            if str(path) not in cache:
                cache[str(path)] = probe(path)
                by_size.setdefault(cache[str(path)]['bytes'], []).append(str(path))
            start, end = float(clip['in']), float(clip['out'])
            if not math.isfinite(start + end) or start < 0 or end <= start or end > cache[str(path)]['seconds'] + .001:
                raise ValueError(f'第{slot}课源区间越界：{path} {start}-{end}')
            total += end - start
        if abs(total - seconds) > .001:
            raise ValueError(f'第{slot}课需{seconds}s，实际分配{total}s，不能用停帧补齐')
    aliases = {}
    for paths in by_size.values():
        for p in paths:
            aliases[p] = digest(p) if len(paths) > 1 else p
    for lesson in plan['lessons']:
        for clip in lesson['clips']:
            key = aliases[str(Path(clip['path']).resolve())]
            start, end = float(clip['in']), float(clip['out'])
            if not plan.get('allow_reuse', False):
                if any(min(end, b) - max(start, a) > .001 for a, b in used.get(key, [])):
                    raise ValueError('存在重复使用的源视频区间；请重新分配')
            used.setdefault(key, []).append((start, end))
    if not seen:
        raise ValueError('没有可渲染的课时')
    if final.exists() and any(not p.is_file() or p.name not in names.values() for p in final.iterdir()):
        raise ValueError('交付目录含不属于本课表的内容，停止以免误覆盖')
    return names, final, seconds, fps


def command(cmd, log):
    with Path(log).open('wb') as f:
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=f)
    if proc.returncode:
        raise ValueError(f'FFmpeg失败，见{log}：{Path(log).read_text(encoding="utf-8", errors="replace")[-1500:]}')


def choose_encoder(choice):
    if choice not in {'auto', 'h264_nvenc', 'libx264'}:
        raise ValueError('未知编码器')
    if choice != 'libx264':
        test = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                               'color=s=320x180:r=25:d=0.2', '-c:v', 'h264_nvenc',
                               '-f', 'null', '-'], capture_output=True, timeout=30)
        if test.returncode == 0:
            return ['-c:v', 'h264_nvenc', '-preset', 'p2', '-rc', 'vbr', '-cq', '22', '-b:v', '0']
        if choice == 'h264_nvenc':
            raise ValueError('NVENC不可用；可将计划encoder改为libx264后使用新过程目录')
    return ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '21']


def frame_count(path):
    p = subprocess.run(['ffprobe', '-v', 'error', '-count_packets', '-select_streams',
                        'v:0', '-show_entries', 'stream=nb_read_packets', '-of', 'json',
                        str(path)], capture_output=True, text=True, timeout=120)
    if p.returncode:
        raise ValueError(f'无法核对帧数：{path}')
    return int(json.loads(p.stdout)['streams'][0]['nb_read_packets'])


def verify(path, seconds, fps, points):
    data = probe(path)
    v = data['video']
    if abs(data['seconds'] - seconds) > .1 or frame_count(path) != round(seconds * fps):
        raise ValueError(f'成品时长或帧数不符：{path}')
    if (v['width'], v['height']) != (1920, 1080):
        raise ValueError('成品画布不符')
    common = ['ffmpeg', '-v', 'error', '-threads', '2']
    for t in sorted(set(points)):
        if t >= seconds:
            continue
        cmd = common + ['-ss', str(max(0, t)), '-i', str(path), '-t', str(min(2, seconds-t)),
                        '-map', '0:v:0', '-map', '0:a:0', '-fps_mode', 'passthrough',
                        '-enc_time_base', '1:90000', '-f', 'null', '-']
        r = subprocess.run(cmd, capture_output=True, timeout=120)
        if r.returncode or r.stderr:
            raise ValueError(f'成品拼接点解码失败：{path} @ {t}')
    r = subprocess.run(common + ['-skip_frame', 'nokey', '-i', str(path), '-an',
                                 '-fps_mode', 'passthrough', '-enc_time_base', '1:90000',
                                 '-f', 'null', '-'], capture_output=True, timeout=900)
    if r.returncode or r.stderr:
        raise ValueError(f'成品关键帧解码失败：{path}')
    return dict(seconds=data['seconds'], bytes=data['bytes'], sha256=digest(path), verified=True)


def run(plan, work):
    names, final, seconds, fps = check_plan(plan)
    work = Path(work).absolute()
    if work.is_symlink() or (work.exists() and getattr(work.lstat(), 'st_file_attributes', 0) & 0x400):
        raise ValueError('过程目录不能是链接/重解析点')
    work = work.resolve()
    parent = final.parent
    if not work.is_relative_to(parent) or work == parent or work.is_relative_to(final) or final.is_relative_to(work):
        raise ValueError('过程目录须在输出父目录内，与交付目录互不包含')
    for lesson in plan['lessons']:
        if any(Path(c['path']).resolve().is_relative_to(work) for c in lesson['clips']):
            raise ValueError('原素材不能位于待清理的过程目录')
    source_paths = {str(Path(c['path']).resolve()) for lesson in plan['lessons'] for c in lesson['clips']}
    source_hashes = {p: digest(p) for p in sorted(source_paths)}
    source_stats = {p: (Path(p).stat().st_size, Path(p).stat().st_mtime_ns) for p in source_paths}
    fingerprint = hashlib.sha256(json.dumps(dict(plan=plan, source_hashes=source_hashes),
                                           ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    marker = work / 'state.json'
    if work.exists():
        if not marker.is_file():
            raise ValueError('过程目录已存在但没有本工具标记，不能接管')
        state = read(marker)
        if state.get('owner') != 'course-video' or state.get('work') != str(work) or state.get('plan_hash') != fingerprint:
            raise ValueError('过程目录不属于此计划，修改计划后请使用新过程目录')
    else:
        work.mkdir(parents=True)
        state = dict(owner='course-video', work=str(work), run_id=str(uuid.uuid4()),
                     plan_hash=fingerprint, final=str(final), plan=plan, source_hashes=source_hashes,
                     completed={}, status='rendering')
        write(marker, state)
    reparse_guard(work)
    stage = work / 'staged'
    stage.mkdir(exist_ok=True)
    encoder = choose_encoder(plan.get('encoder', 'auto'))
    for lesson in sorted(plan['lessons'], key=lambda x: x['slot']):
        slot = lesson['slot']
        dest = stage / names[slot]
        prior = state['completed'].get(str(slot))
        existing = final / names[slot]
        reusable = dest if dest.exists() else existing
        if prior and reusable.is_file() and digest(reusable) == prior['sha256']:
            print(f'[复用已核验课时] {slot}', flush=True)
            continue
        parts, elapsed, frames_so_far, joins = [], 0., 0, []
        for i, clip in enumerate(lesson['clips']):
            frames = round((float(clip['out']) - float(clip['in'])) * fps)
            if i == len(lesson['clips']) - 1:
                frames = round(seconds * fps) - frames_so_far
            if frames <= 0:
                raise ValueError('片段过短，无法分配正整数视频帧')
            duration = frames / fps
            part = work / f'{slot:03d}_{i:03d}.mp4'
            frames_so_far += frames
            if part.exists():
                try:
                    cached_frames = frame_count(part)
                except (ValueError, KeyError, OSError, subprocess.SubprocessError):
                    cached_frames = -1
                if cached_frames != frames:
                    part.rename(work / f'{slot:03d}_{i:03d}.invalid-{uuid.uuid4().hex}.mp4')
            if not part.exists():
                print(f'[渲染] 第{slot}课 片段{i+1}/{len(lesson["clips"])} {duration:.2f}s', flush=True)
                cmd = ['ffmpeg', '-v', 'error', '-y', '-threads', '2', '-ss', str(clip['in']),
                       '-i', clip['path'], '-map', '0:v:0', '-map', '0:a:0',
                       '-vf', f'scale=1920:1080:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,setpts=PTS-STARTPTS,fps={fps},tpad=stop_mode=clone:stop_duration=0.5',
                       '-af', f'aresample=44100:async=1:first_pts=0,apad,atrim=duration={duration}',
                       '-frames:v', str(frames), '-t', str(duration)] + encoder + [
                           '-pix_fmt', 'yuv420p', '-video_track_timescale', '90000',
                           '-c:a', 'aac', '-ar', '44100', '-ac', '2', '-b:a', '128k', str(part)]
                render_progress(cmd, work / f'{slot:03d}_{i:03d}.log', slot)
            if frame_count(part) != frames:
                raise ValueError(f'中间片段帧数不符：{part}')
            joins.append(elapsed)
            elapsed += duration
            parts.append(part)
        concat = work / f'{slot:03d}.ffconcat'
        concat.write_text('ffconcat version 1.0\n' + '\n'.join(
            "file '" + str(p).replace('\\', '/').replace("'", "'\\''") + "'" for p in parts), encoding='utf-8')
        command(['ffmpeg', '-v', 'error', '-y', '-safe', '0', '-f', 'concat', '-i', str(concat),
                 '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy', '-t', str(seconds),
                 '-movflags', '+faststart', str(dest)], work / f'{slot:03d}_join.log')
        state['completed'][str(slot)] = verify(dest, seconds, fps,
            [0, seconds/3, seconds*2/3, max(0, seconds-2)] + [max(0, t-1) for t in joins])
        write(marker, state)
        print(f'[课时完成] {slot}', flush=True)
    for source, stat in source_stats.items():
        if (Path(source).stat().st_size, Path(source).stat().st_mtime_ns) != stat:
            raise ValueError('渲染期间原素材发生变化，停止发布，请核对后使用新过程目录')
    final.mkdir(parents=True, exist_ok=True)
    # Publish only validated videos. Existing unrelated or changed files are never overwritten.
    for slot in sorted(int(x) for x in state['completed']):
        src, target = stage / names[slot], final / names[slot]
        if target.exists():
            if digest(target) != state['completed'][str(slot)]['sha256']:
                raise ValueError(f'同名交付文件内容不同，不覆盖：{target}')
        elif src.exists():
            src.rename(target)
        else:
            raise ValueError('已核验文件丢失，不能发布')
    delivered = []
    for slot, name in names.items():
        target = final / name
        if target.exists():
            known = state['completed'].get(str(slot))
            if not known or digest(target) != known['sha256']:
                # Existing names/durations alone are not evidence of successful rendering.
                verify(target, seconds, fps, [0, seconds/3, seconds*2/3, max(0, seconds-2)])
            delivered.append(slot)
    missing = sorted(set(names) - set(delivered))
    state.update(status='complete' if not missing else 'partial', missing_slots=missing,
                 delivered={str(k): dict(name=names[k], sha256=digest(final/names[k])) for k in delivered})
    write(marker, state)
    print(json.dumps(dict(status=state['status'], final=str(final), videos=len(delivered), missing_slots=missing), ensure_ascii=False), flush=True)
    return state


def render_progress(cmd, log, slot):
    cmd = cmd[:1] + ['-progress', 'pipe:1', '-stats_period', '5', '-nostats'] + cmd[1:]
    with Path(log).open('wb') as f:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=f, text=True,
                              encoding='utf-8', errors='replace') as process:
            for line in process.stdout:
                if line.startswith('out_time='):
                    print(f'[第{slot}课进度] {line.strip().split("=",1)[1]}', flush=True)
            process.wait()
            if process.returncode:
                raise ValueError(f'渲染失败，日志：{log}')


def reparse_guard(root):
    for p in [root, *root.rglob('*')]:
        if p.is_symlink() or getattr(p.lstat(), 'st_file_attributes', 0) & 0x400:
            raise ValueError(f'过程目录含链接/重解析点，不能安全清理：{p}')


def cleanup(work):
    work = Path(work).absolute()
    if work.is_symlink() or (work.exists() and getattr(work.lstat(), 'st_file_attributes', 0) & 0x400):
        raise ValueError('过程目录不能是链接/重解析点')
    work = work.resolve()
    state = read(work / 'state.json')
    if state.get('owner') != 'course-video' or state.get('work') != str(work) or state.get('status') != 'complete':
        raise ValueError('仅允许清理本工具标记且已完整交付的过程目录')
    final = Path(state['final']).resolve()
    if final.is_relative_to(work) or work.is_relative_to(final) or not work.is_relative_to(final.parent) or work == final.parent:
        raise ValueError('清理路径与交付目录关系不安全')
    reparse_guard(work)
    allowed = {'state.json', 'state.json.tmp', 'staged'}
    stage_names = set(expected_names(state['plan']).values())
    for lesson in state['plan']['lessons']:
        slot = lesson['slot']
        allowed.update({f'{slot:03d}.ffconcat', f'{slot:03d}_join.log'})
        for i in range(len(lesson['clips'])):
            allowed.update({f'{slot:03d}_{i:03d}.mp4', f'{slot:03d}_{i:03d}.log'})
    for p in work.iterdir():
        invalid_cache = re.fullmatch(r'\d{3}_\d{3}\.invalid-[0-9a-f]{32}\.mp4', p.name)
        if p.name not in allowed and not invalid_cache:
            raise ValueError(f'过程目录出现非本工具文件，不能自动删除：{p.name}')
        if p.is_dir() and (p.name != 'staged' or any(not x.is_file() or x.name not in stage_names for x in p.iterdir())):
            raise ValueError('过程目录出现未登记的子目录或文件，不能自动删除')
    for lesson in state['plan']['lessons']:
        if any(Path(c['path']).resolve().is_relative_to(work) for c in lesson['clips']):
            raise ValueError('过程目录包含计划原素材，禁止删除')
    if {p.name for p in final.iterdir()} != {x['name'] for x in state['delivered'].values()}:
        raise ValueError('交付目录内容发生变化，不能清理')
    for item in state['delivered'].values():
        if digest(final/item['name']) != item['sha256']:
            raise ValueError('交付文件内容变化，不能清理过程文件')
    shutil.rmtree(work)
    print(f'[清理完成] 最终仅保留课程视频：{final}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('extract-docx'); p.add_argument('--schedule', required=True); p.add_argument('--out', required=True)
    p = sub.add_parser('inventory'); p.add_argument('--source', required=True); p.add_argument('--exclude', action='append', default=[]); p.add_argument('--out', required=True)
    for verb in ['check', 'run']:
        p = sub.add_parser(verb); p.add_argument('--plan', required=True)
        if verb == 'run': p.add_argument('--work-dir', required=True)
    p = sub.add_parser('cleanup'); p.add_argument('--work-dir', required=True)
    args = parser.parse_args()
    try:
        if args.cmd == 'extract-docx':
            data = extract_docx(args.schedule); write(args.out, data)
            print(f'提取{len(data["topics"])}个主题，共{sum(t["hours"] for t in data["topics"])}课时；请核对并填写素材计划。')
        elif args.cmd == 'inventory':
            write(args.out, inventory(args.source, args.exclude))
        elif args.cmd == 'check':
            names, final, seconds, fps = check_plan(read(args.plan))
            print(json.dumps(dict(expected_lessons=len(names), planned_lessons=len(read(args.plan)['lessons']), final=str(final), seconds=seconds, fps=fps), ensure_ascii=False))
        elif args.cmd == 'run':
            run(read(args.plan), args.work_dir)
        else:
            cleanup(args.work_dir)
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f'失败：{exc}', file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8'); sys.stderr.reconfigure(encoding='utf-8')
    raise SystemExit(main())
