"""manage.py config_check --env-file <path> [--schema]: check an env file before a deploy (issue 0020).

Validates every declared setting (mulearnbackend/config_settings.py) for the file's MULEARN_ENV,
prints every problem in one run, never prints a secret's value, and exits 1 on any problem.

--schema also checks that the database this process is configured for has applied every alter in
schema/REQUIRED (issue 0052), as the file's SCHEMA_CHECK says: with enforce a missing alter is a
problem, with warn it's printed as a warning. Run it with the target environment's settings, as a
deploy's pre-flight does in the new release's image.
"""

from pathlib import Path

from decouple import RepositoryEnv
from django.core.management.base import BaseCommand, CommandError

from building_blocks import config
from building_blocks.health import schema as schema_check


class Command(BaseCommand):
    help = "Check every declared setting in an env file for its MULEARN_ENV. Exits 1 on any problem."

    def add_arguments(self, parser):
        parser.add_argument("--env-file", required=True, help="The env file to check, for example .env.production")
        parser.add_argument(
            "--schema",
            action="store_true",
            help="Also check the configured database has applied every alter in schema/REQUIRED.",
        )

    def handle(self, *args, env_file, schema=False, **options):
        path = Path(env_file)
        if not path.is_file():
            raise CommandError(f"No env file at {path}.")
        source = RepositoryEnv(str(path)).data.get
        try:
            env = config.environment(source)
        except config.ConfigError:
            env = None
        found = config.problems(source)
        if schema:
            found += self._schema_problems(source)
        if found:
            for problem in found:
                self.stderr.write(f"- {problem}")
            target = env or "an invalid MULEARN_ENV"
            self.stderr.write(f"{len(found)} problem(s) in {path.name} for {target}.")
            raise SystemExit(1)
        self.stdout.write(f"{path.name}: every declared setting is valid for {env}.")

    def _schema_problems(self, source) -> list[str]:
        try:
            mode = config.value("SCHEMA_CHECK", source)
        except config.ConfigError:
            mode = schema_check.WARN  # the file's value is invalid, which is already a problem
        result = schema_check.check(mode)
        if not result.passed:
            return [result.message()]
        if result.missing or result.unknown:
            self.stderr.write(f"Warning: {result.message()}")
        else:
            self.stdout.write(result.message())
        return []
