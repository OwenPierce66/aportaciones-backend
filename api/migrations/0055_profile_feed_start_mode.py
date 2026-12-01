from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0054_moderation_and_feed_topics"),
    ]

    operations = [
        migrations.AddField(
            model_name="profile",
            name="feed_start_mode",
            field=models.CharField(
                choices=[("general", "General"), ("temas", "Mis temas")],
                default="general",
                max_length=10,
                verbose_name="home feed start mode",
            ),
        ),
    ]
