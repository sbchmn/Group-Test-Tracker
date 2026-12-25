"""Run offline assistant evaluations on each saved configuration change in staging."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def profile():
    # Only the operator's prompts and model selection enter the isolated test process.
    from app import assistant_prompts, create_app, db
    from app.models import NotificationConfig
    from app.result_analysis.settings import DEFAULT_MODELS, PROVIDERS

    keys = [*assistant_prompts.SECTIONS, 'qa_instructions', 'qa_model', 'result_analysis_provider',
            *(f'result_analysis_{provider}_model' for provider in PROVIDERS)]
    with create_app().app_context():
        settings = dict(db.session.query(NotificationConfig.key, NotificationConfig.value)
                        .filter(NotificationConfig.key.in_(keys)).all())
    provider = settings.get('result_analysis_provider') or 'openai'
    model = settings.get('qa_model') or settings.get(f'result_analysis_{provider}_model') or DEFAULT_MODELS[provider]
    return dict(settings=assistant_prompts.snapshot(settings), provider=provider, model=model)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--watch', action='store_true', help='recheck saved prompts and model every 30 seconds')
    parser.add_argument('--saved', action='store_true', help='read the current operator prompts and model')
    args = parser.parse_args()
    last = None
    while True:
        selected = profile() if args.watch or args.saved else {}
        if selected != last:
            env = {**os.environ, 'ASSISTANT_EVAL_PROFILE': json.dumps(selected, ensure_ascii=False)}
            result = subprocess.run([
                sys.executable, '-m', 'pytest', '-q', '--disable-warnings', '--tb=short',
                'tests/test_assistant_evaluations.py', 'tests/test_guarantees.py',
                'tests/test_assistant_prompts.py', 'tests/test_assistant.py', 'tests/test_model_plan.py',
                'tests/test_peptide_chat.py', 'tests/test_bot_facts.py', 'tests/test_result_chat.py',
                'tests/test_chat_cost.py',
            ], cwd=Path(__file__).resolve().parents[1], env=env)
            last = selected
            if not args.watch:
                return result.returncode
        time.sleep(30)


if __name__ == '__main__':
    sys.exit(main())
