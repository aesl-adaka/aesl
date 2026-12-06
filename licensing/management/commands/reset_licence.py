"""Send a device back to trial mode without deleting its payment history."""

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from licensing.models import Registration, trial_duration


class Command(BaseCommand):
    help = (
        "Clear a device licence and restart its trial. Bound licence keys are "
        "revoked so the desktop app cannot re-activate them."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--fingerprint",
            action="append",
            default=[],
            help="Device fingerprint (the ID shown in Settings > Billing).",
        )
        parser.add_argument(
            "--email",
            action="append",
            default=[],
            help="Email address stored on the registration.",
        )
        parser.add_argument(
            "--license-key",
            action="append",
            default=[],
            help="Licence key bound to the device.",
        )
        parser.add_argument(
            "--minutes",
            type=int,
            default=None,
            help=(
                "Optional shorter trial length for testing. Leave unset to use "
                "the configured trial (30 days by default)."
            ),
        )
        parser.add_argument(
            "--all",
            action="store_true",
            help="Reset every registered device. Requires --yes.",
        )
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Confirm --all.",
        )

    def handle(self, *args, **options):
        fingerprints = [value.strip() for value in options["fingerprint"] if value]
        emails = [value.strip() for value in options["email"] if value]
        keys = [value.strip().upper() for value in options["license_key"] if value]

        if not any([fingerprints, emails, keys, options["all"]]):
            raise CommandError(
                "Choose a device with --fingerprint, --email, --license-key, "
                "or use --all --yes."
            )

        if options["all"] and not options["yes"]:
            raise CommandError("Refusing to reset every device without --yes.")

        duration = trial_duration()
        minutes = options.get("minutes")

        if minutes is not None:
            if minutes <= 0:
                raise CommandError(
                    "The trial minutes must be greater than zero."
                )
            duration = timedelta(minutes=minutes)

        if duration <= timedelta(0):
            raise CommandError("The trial length must be greater than zero.")

        query = Q()
        if fingerprints:
            query |= Q(fingerprint__in=fingerprints)
        if emails:
            query |= Q(email__in=emails)
        if keys:
            query |= Q(license_key__in=keys) | Q(license_keys__key__in=keys)

        registrations = list(
            Registration.objects.filter(query).distinct()
            if any([fingerprints, emails, keys])
            else Registration.objects.all()
        )

        if not registrations:
            raise CommandError(
                "No matching device was found. Check the fingerprint or email."
            )

        reset_count = 0

        with transaction.atomic():
            for registration in registrations:
                revoked_keys = registration.reset_to_trial(duration)

                for key in revoked_keys:
                    self.stdout.write(
                        f"  revoking {key.key} "
                        f"(was valid until {key.expires_at:%Y-%m-%d %H:%M})"
                    )

                reset_count += 1

                self.stdout.write(
                    f"Reset {registration.device_name or 'device'} "
                    f"({registration.fingerprint}) to a {duration} trial."
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"Reset {reset_count} device(s). Restart the desktop app, then "
                "press 'Refresh licence status' if it does not update by itself."
            )
        )
