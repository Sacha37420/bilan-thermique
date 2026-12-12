"""Passage à l'IA du lab (chantier « modal-ia », I4) — schéma.

`AiKeyVault` (table `ai_key_vault` : clés Claude/Mistral/Albert et préférences de
fournisseur par `sub`) est retirée, après avoir été vidée par 0030. La tâche
`extract_document` paie avec le compte Modal de `Job.owner_sub` (déjà présent).
"""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0030_purger_cles_ia'),
    ]

    operations = [
        migrations.DeleteModel(name='AiKeyVault'),
    ]
