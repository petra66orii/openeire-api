from django.db import migrations, models


def classify_existing_subscribers(apps, schema_editor):
    Subscriber = apps.get_model("home", "NewsletterSubscriber")
    subscribers = Subscriber.objects.using(schema_editor.connection.alias)
    for subscriber in subscribers.exclude(source="").only("id", "source").iterator():
        if subscriber.source.strip().lower().startswith("real_estate"):
            subscribers.filter(pk=subscriber.pk).update(audience="real_estate")


class Migration(migrations.Migration):
    dependencies = [("home", "0003_newslettersubscriber_brevo_fields")]

    operations = [
        migrations.AddField(
            model_name="newslettersubscriber",
            name="audience",
            field=models.CharField(
                choices=[("art_prints", "Art prints"), ("real_estate", "Real estate tips")],
                default="art_prints",
                max_length=16,
            ),
        ),
        migrations.RunPython(classify_existing_subscribers, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="newslettersubscriber",
            constraint=models.UniqueConstraint(
                fields=("email", "audience"), name="home_newsletter_email_audience_uniq"
            ),
        ),
        migrations.AlterField(
            model_name="newslettersubscriber",
            name="email",
            field=models.EmailField(max_length=254),
        ),
    ]
