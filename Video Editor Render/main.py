import os
import shlex
import random
import asyncio
import subprocess
from pathlib import Path

import boto3
from anthropic import Client
from pydantic import BaseModel
from faster_whisper import WhisperModel
from render import TaskContext, Workflows, Retry, Render

BUCKET_NAME = 'render-editor-bucket'

app = Workflows(default_retry=Retry(max_retries=5, wait_duration_ms=1000))

client = Client()
render = Render()
s3 = boto3.client('s3', region_name='eu-central-1')


class Retakes(BaseModel):
    ids: list[int]


class Metadata(BaseModel):
    title: str
    description: str
    timestamps: list[str]


class Clip(BaseModel):
    title: str
    start: float
    end: float


class Clips(BaseModel):
    clips: list[Clip]



@app.task
def transcribe(ctx: TaskContext, video_key: str) -> dict:
    s3.download_file(BUCKET_NAME, video_key, video_key)

    model = WhisperModel('base', device='cpu', compute_type='int8')
    segments, _ = model.transcribe(video_key, vad_filter=True, word_timestamps=True)

    utterances = []
    for segment in segments:
        for word in segment.words:
            text = word.word.strip()
            last = utterances[-1] if utterances else None

            if last and word.start - last['end'] <= 0.35 and not last['text'].endswith(('.', '?', '!')):
                last['end'] = word.end
                last['text'] += f' {text}'
            else:
                utterances.append({'start': word.start, 'end': word.end, 'text': text})

    return {'utterances': utterances}


@app.task
def detect_retakes(ctx: TaskContext, utterances: list) -> dict:
    lines = []
    previous_end = 0

    for i, utterance in enumerate(utterances):
        pause = utterance['start'] - previous_end
        lines.append(f'#{i} [pause {pause:.1f}s] {utterance["text"]}')
        previous_end = utterance['end']

    response = client.messages.parse(
        model='claude-opus-5-5',
        max_tokens=16000,
        system='Each line is an utterance from a video recording with the pause before it. After a mistake, the speaker pauses and records the passage again. Return the ids of all failed takes, keeping the last attempt.',
        messages=[{'role': 'user', 'content': '\n'.join(lines)}],
        output_format=Retakes
    )

    return {'retakes': [utterances[i] for i in response.parsed_output.ids]}


@app.task
def plan_cuts(ctx: TaskContext, retakes: list, utterances: list) -> dict:
    keeps = []
    transcript = []
    duration = 0

    for utterance in utterances:
        if utterance in retakes:
            continue

        start = max(utterance['start'] - 0.15, 0)
        end = utterance['end'] + 0.15

        if keeps and start <= keeps[-1][1]:
            duration += end - keeps[-1][1]
            keeps[-1][1] = end
        else:
            duration += end - start
            keeps.append([start, end])

        new_start = duration - (end - utterance['start'])
        new_end = duration - (end - utterance['end'])
        transcript.append(f'[{new_start:.1f}s-{new_end:.1f}s] {utterance["text"]}')

    return {'keeps': keeps, 'transcript': '\n'.join(transcript)}


@app.task
def cut_video(ctx: TaskContext, video_key: str, keeps: list) -> str:
    s3.download_file(BUCKET_NAME, video_key, video_key)

    expression = '+'.join(f'between(t,{start},{end})' for start, end in keeps)
    output_key = f'{Path(video_key).stem}_cut.mp4'

    cmd = ['ffmpeg', '-y', '-v', 'error', '-i', video_key, '-vf', f"select='{expression}',setpts=N/FRAME_RATE/TB", '-af', f"aselect='{expression}',asetpts=N/SR/TB", output_key]
    subprocess.run(cmd, check=True)

    s3.upload_file(output_key, BUCKET_NAME, output_key)

    return output_key



@app.task
def generate_metadata(ctx: TaskContext, transcript: str) -> dict:
    response = client.messages.parse(
        model='claude-opus-5-5',
        max_tokens=16000,
        system='Write a YouTube title, description and chapter timestamps (like "0:00 Intro") for this video transcript.',
        messages=[{'role': 'user', 'content': transcript}],
        output_format=Metadata
    )

    return response.parsed_output.model_dump()


@app.task
def find_clips(ctx: TaskContext, transcript: str) -> dict:
    response = client.messages.parse(
        model='claude-opus-5-5',
        max_tokens=16000,
        system='Find the segments of this video transcript that work as standalone short clips of about 30 seconds.',
        messages=[{'role': 'user', 'content': transcript}],
        output_format=Clips
    )

    return response.parsed_output.model_dump()


@app.task
def render_clip(ctx: TaskContext, video_key:str, clip: dict, index: int) -> str:
    if random.random() >= 0.5:
        raise Exception('Random fail')

    s3.download_file(BUCKET_NAME, video_key, video_key)

    output_key = f'{Path(video_key).stem}_clip_{index}.mp4'

    cmd = ['ffmpeg', '-y', '-v', 'error', '-ss', str(clip['start']), '-to', str(clip['end']), '-i', video_key, output_key]
    subprocess.run(cmd, check=True)

    s3.upload_file(output_key, BUCKET_NAME, output_key)

    return output_key


@app.task
def edit_video(ctx: TaskContext, video_key: str, instructions: str) -> str:
    s3.download_file(BUCKET_NAME, video_key, video_key)

    sandbox = render.sandboxes.create(env={'ANTHROPIC_API_KEY': os.getenv('ANTHROPIC_API_KEY')}, timeout_seconds=1800, wait=True)
    render.sandboxes.copy_to(sandbox.id, video_key, '/root/input.mp4')

    prompt = f'Edit /root/input.mp4 with ffmpeg and save the result as /root/output.mp4. Instructions: {instructions}'
    command = f'apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y curl ffmpeg && curl -fsSL https://claude.ai/install.sh | bash && /root/.local/bin/claude -p {shlex.quote(prompt)} --allowedTools Bash'

    for event in render.sandboxes.exec(sandbox.id, command):
        print(event)

    output_key = f'{Path(video_key).stem}_edited.mp4'
    render.sandboxes.copy_from(sandbox.id, '/root/output.mp4', output_key)
    render.sandboxes.terminate(sandbox.id)

    s3.upload_file(output_key, BUCKET_NAME, output_key)

    return output_key


@app.task
async def transcribe_video(ctx: TaskContext, video_key: str, instructions: str = '') -> dict:
    transcription = await ctx.run(transcribe, video_key)
    utterances = transcription['utterances']
    detection = await ctx.run(detect_retakes, utterances)
    plan = await ctx.run(plan_cuts, detection['retakes'], utterances)
    cut_key, metadata, clips = await asyncio.gather(
        ctx.run(cut_video, video_key, plan['keeps']),
        ctx.run(generate_metadata, plan['transcript']),
        ctx.run(find_clips, plan['transcript']),
    )

    jobs = [ctx.run(render_clip, cut_key, clip, i) for i, clip in enumerate(clips['clips'])]

    if instructions:
        jobs.append(ctx.run(edit_video, cut_key, instructions))

    output_keys = await asyncio.gather(*jobs)

    return {
        'retakes': detection['retakes'],
        'keeps': plan['keeps'],
        'transcript': plan['transcript'],
        'cut_key': cut_key, 
        'metadata': metadata,
        'clips': clips['clips'],
        'output_keys': output_keys
    }



if __name__ == '__main__':
    app.start()
