import boto3
from flask import Flask, redirect, render_template, request
from render import Render

BUCKET_NAME = 'render-editor-bucket'

app = Flask(__name__)

s3 = boto3.client('s3', region_name='eu-central-1')
render = Render()


@app.route('/', methods=['GET', 'POST'])
def index():
    if request.method == 'POST':
        video = request.files['video']
        s3.upload_fileobj(video, BUCKET_NAME, video.filename)

        task_run = render.workflows.start_task('render-editor-repo-docker/transcribe_video', [video.filename, request.form['instructions']])

        return redirect(f'/runs/{task_run.id}')

    return render_template('index.html')


@app.route('/runs/<run_id>')
def show_run(run_id):
    task_run = render.workflows.get_task_run(run_id)

    if not task_run.results:
        return render_template('run.html', status=task_run.status)

    result = task_run.results[0]

    downloads = {}
    for key in [result['cut_key']] + result['output_keys']:
        downloads[key] = s3.generate_presigned_url('get_object', Params={'Bucket': BUCKET_NAME, 'Key': key}, ExpiresIn=3600)

    return render_template('run.html', status=task_run.status, result=result, downloads=downloads)
