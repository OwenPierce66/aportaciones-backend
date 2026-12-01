import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0056_user_blocks_and_terms"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProfileEarning",
            fields=[
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="created at")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="updated at")),
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("provider", models.CharField(choices=[("stripe", "Stripe"), ("google_play", "Google Play")], max_length=16)),
                ("reference", models.CharField(max_length=255)),
                ("gross_cents", models.PositiveIntegerField()),
                ("currency", models.CharField(max_length=3)),
                ("gross_mxn_cents", models.PositiveIntegerField()),
                ("fee_cents", models.PositiveIntegerField()),
                ("commission_cents", models.PositiveIntegerField()),
                ("net_cents", models.PositiveIntegerField()),
                ("refunded_cents", models.PositiveIntegerField(default=0)),
                ("disputed", models.BooleanField(default=False)),
                ("charged_at", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("payer", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="earnings_given", to=settings.AUTH_USER_MODEL)),
                ("subscription", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="earnings", to="api.subscription")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="earnings", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "ordering": ["-charged_at"],
                "indexes": [models.Index(fields=["user", "available_at"], name="earning_user_available_idx")],
                "constraints": [models.UniqueConstraint(fields=("provider", "reference"), name="unique_earning_charge")],
            },
        ),
        migrations.CreateModel(
            name="EarningPayout",
            fields=[
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="created at")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="updated at")),
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("amount_cents", models.PositiveIntegerField()),
                ("holder_name", models.CharField(max_length=120)),
                ("clabe", models.CharField(blank=True, default="", max_length=18)),
                ("status", models.CharField(choices=[("requested", "Pedido"), ("paid", "Pagado"), ("rejected", "Rechazado"), ("canceled", "Cancelado")], default="requested", max_length=16)),
                ("paid_at", models.DateTimeField(blank=True, null=True)),
                ("reference", models.CharField(blank=True, default="", max_length=120)),
                ("note", models.CharField(blank=True, default="", max_length=300)),
                ("reviewed_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="payouts_reviewed", to=settings.AUTH_USER_MODEL)),
                ("user", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="payouts", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "ordering": ["-created_at"],
                "indexes": [models.Index(fields=["status", "created_at"], name="payout_status_date_idx")],
                "constraints": [models.UniqueConstraint(condition=models.Q(("status", "requested")), fields=("user",), name="one_requested_payout_per_user")],
            },
        ),
    ]
