"""manage.py service_client: create, rotate, disable or list the internal API's service clients (issue 0090).

    manage.py service_client create discord-bot --scope contributions.write --act-as discord_member \\
        --reason "The Discord bot records members' submissions" --by <your user id>
    manage.py service_client rotate discord-bot --grace-hours 24 --reason "Quarterly rotation" --by <your user id>
    manage.py service_client disable discord-bot --reason "Secret leaked" --by <your user id>
    manage.py service_client list

create and rotate print the new secret once: put it straight into the client's secret store. Only
its hash is kept. During a rotation the old secret keeps working for --grace-hours (default 24; 0
ends it now). Each change is logged with --by and --reason (building_blocks/auth/service_clients.py).
list shows each client's scopes, capabilities, quota and state, never a secret.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError

from building_blocks import clock
from building_blocks.auth import service_clients

ACTIONS = ("create", "rotate", "disable", "list")


class Command(BaseCommand):
    help = "Create, rotate or disable a service client of the internal API, or list them."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=ACTIONS)
        parser.add_argument("name", nargs="?", help="The client's name, such as discord-bot.")
        parser.add_argument(
            "--scope", action="append", default=[], help="A scope it may call, '<module>.<action>' (create; repeat)."
        )
        parser.add_argument(
            "--act-as",
            action="append",
            default=[],
            choices=sorted(service_clients.CAPABILITIES),
            help="A capability to act for members (create; repeat).",
        )
        parser.add_argument("--quota", type=int, default=600, help="Calls a minute (create; default 600).")
        parser.add_argument(
            "--grace-hours", type=int, default=24, help="How long the old secret keeps working (rotate; default 24)."
        )
        parser.add_argument("--reason", default="", help="Why it changes; logged with the change.")
        parser.add_argument("--by", default="", help="Who changes it, such as your user id; logged with the change.")

    def handle(self, *args, action, name, scope, act_as, quota, grace_hours, reason, by, **options):
        if action == "list":
            self.show_all()
            return
        if name is None:
            raise CommandError(f'Usage: service_client {action} <name> ... --reason "..." --by <who>.')
        try:
            if action == "create":
                issued = service_clients.create_client(
                    name, scopes=scope, act_as=act_as, quota_per_minute=quota, operator=by, reason=reason
                )
            elif action == "rotate":
                issued = service_clients.rotate_secret(name, grace_hours=grace_hours, operator=by, reason=reason)
            else:
                service_clients.disable_client(name, operator=by, reason=reason)
                self.stdout.write(f"{name} is disabled: every secret it had is refused from now on.")
                return
        except (ValueError, LookupError) as error:
            raise CommandError(str(error)) from None
        except IntegrityError:
            raise CommandError(f"A client named {name} was created at the same moment; nothing was saved.") from None
        self.stdout.write(f"{issued.name}'s secret, shown only now: put it in the client's secret store.")
        self.stdout.write(issued.secret)
        if action == "rotate":
            until = "now" if grace_hours == 0 else f"for {grace_hours} h"
            self.stdout.write(f"The previous secret keeps working {until}.")

    def show_all(self):
        from building_blocks.models import ServiceClient

        clients = ServiceClient.objects.order_by("name")
        now = clock.now()
        for client in clients:
            state = "active" if client.active else "disabled"
            rotation = ""
            if client.previous_valid_until is not None and client.previous_valid_until > now:
                rotation = f", previous secret until {client.previous_valid_until:%Y-%m-%d %H:%M} UTC"
            act_as = ", ".join(client.act_as) or "none"
            self.stdout.write(
                f"{client.name}: {state}; scopes {', '.join(client.scopes)}; act as {act_as}; "
                f"{client.quota_per_minute} calls a minute{rotation}"
            )
        if not clients:
            self.stdout.write("No service clients.")
