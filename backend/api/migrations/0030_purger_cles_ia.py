"""Efface les clés d'IA saisies par les utilisateurs (chantier « modal-ia », D6).

L'IA de bilan-thermique passe désormais par l'IA du lab (Modal, par oauth-hub) :
plus aucune clé de fournisseur (Claude, Mistral, Albert) n'est gardée ici. Les
lignes de `ai_key_vault` sont supprimées AVANT que la migration 0031 ne retire la
table, pour qu'aucune clé ne survive dans une sauvegarde prise entre les deux. Les
titulaires sont prévenus à part pour révoquer leur clé chez le fournisseur.

Sans retour arrière possible : une clé effacée ne se reconstitue pas (le retour
arrière ne fait rien, la table recréée par 0031 reste vide).
"""
from django.db import migrations


def purger(apps, schema_editor):
    # Suppression directe (aucun signal, aucune cascade) : la valeur chiffrée
    # n'est jamais lue ni déchiffrée.
    apps.get_model('api', 'AiKeyVault')._base_manager.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0029_recalcul'),
    ]

    operations = [
        migrations.RunPython(purger, migrations.RunPython.noop),
    ]
