"""Un import météo est privé : la même série importée par deux comptes donne deux jeux. L'empreinte n'est
plus unique à elle seule, mais par compte. Aucune donnée modifiée."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0031_lab_ai'),
    ]

    operations = [
        migrations.AlterField(
            model_name='weatherdataset',
            name='series_hash',
            field=models.CharField(max_length=64),
        ),
        migrations.AddConstraint(
            model_name='weatherdataset',
            constraint=models.UniqueConstraint(fields=('series_hash', 'owner_sub'), name='meteo_serie_unique_par_compte'),
        ),
    ]
