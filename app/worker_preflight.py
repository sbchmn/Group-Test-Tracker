"""Build-time compatibility check for managed worker topology 2."""

from . import create_app


def main():
    app = create_app({
        'TESTING': True,
        'SECRET_KEY': 'worker-build-check-only',
        'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
    })
    result = app.test_cli_runner().invoke(args=['run-worker', '--help'])
    if result.exit_code:
        raise SystemExit('This application revision does not expose run-worker.')
    print('Application revision supports run-worker.')


if __name__ == '__main__':
    main()
