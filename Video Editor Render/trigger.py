from dotenv import load_dotenv
from render import Render

load_dotenv()

run = Render().workflows.run_task('render-editor-repo-docker/transcribe_video', ['testrecording.mkv'])
print(run.results[0])
