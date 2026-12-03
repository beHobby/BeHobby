"""The EU countries with their standard VAT rate (as known end of 2026: check before relying on them), their
own-language name for address labels and the postcodes outside the EU VAT area; a few common non-EU countries.
Countries created earlier from orders kept their code as name: they get their real name."""

from django.db import migrations

EU = [
    # code, name, label name, standard VAT %, postcode prefixes outside the EU VAT area
    ("AT", "Austria", "Österreich", "20", []),
    ("BE", "Belgium", "Belgique / België", "21", []),
    ("BG", "Bulgaria", "България", "20", []),
    ("HR", "Croatia", "Hrvatska", "25", []),
    ("CY", "Cyprus", "Κύπρος", "19", []),
    ("CZ", "Czechia", "Česko", "21", []),
    ("DK", "Denmark", "Danmark", "25", []),
    ("EE", "Estonia", "Eesti", "24", []),
    ("FI", "Finland", "Suomi", "25.5", ["22"]),  # Åland
    ("FR", "France", "France", "20", ["971", "972", "973", "974", "976"]),  # overseas departments
    ("DE", "Germany", "Deutschland", "19", ["78266", "27498"]),  # Büsingen, Heligoland
    ("GR", "Greece", "Ελλάδα", "24", ["63086"]),  # Mount Athos
    ("HU", "Hungary", "Magyarország", "27", []),
    ("IE", "Ireland", "Ireland", "23", []),
    ("IT", "Italy", "Italia", "22", ["23041", "22061"]),  # Livigno, Campione d'Italia
    ("LV", "Latvia", "Latvija", "21", []),
    ("LT", "Lithuania", "Lietuva", "21", []),
    ("LU", "Luxembourg", "Luxembourg", "17", []),
    ("MT", "Malta", "Malta", "18", []),
    ("NL", "Netherlands", "Nederland", "21", []),
    ("PL", "Poland", "Polska", "23", []),
    ("PT", "Portugal", "Portugal", "23", []),
    ("RO", "Romania", "România", "21", []),
    ("SK", "Slovakia", "Slovensko", "23", []),
    ("SI", "Slovenia", "Slovenija", "22", []),
    ("ES", "Spain", "España", "21", ["35", "38", "51", "52"]),  # Canary Islands, Ceuta, Melilla
    ("SE", "Sweden", "Sverige", "25", []),
]
OTHERS = [
    ("GB", "United Kingdom", "United Kingdom"), ("US", "United States", "USA"), ("CH", "Switzerland", "Schweiz / Suisse"),
    ("NO", "Norway", "Norge"), ("CA", "Canada", "Canada"), ("AU", "Australia", "Australia"), ("JP", "Japan", "Japan"),
    ("IS", "Iceland", "Ísland"), ("LI", "Liechtenstein", "Liechtenstein"), ("MC", "Monaco", "Monaco"),
]


def forwards(apps, schema_editor):
    Country = apps.get_model("core", "Country")
    for code, name, label, rate, excluded in EU:
        c, _ = Country.objects.get_or_create(code=code, defaults={"name": name})
        if not c.name or c.name == code:
            c.name = name
        c.is_eu, c.standard_vat_rate, c.label_name = True, rate, c.label_name or label
        c.vat_excluded_postcode_prefixes = c.vat_excluded_postcode_prefixes or excluded
        c.save()
    for code, name, label in OTHERS:
        c, _ = Country.objects.get_or_create(code=code, defaults={"name": name})
        if not c.name or c.name == code:
            c.name = name
        c.label_name = c.label_name or label
        c.save()


class Migration(migrations.Migration):
    dependencies = [("core", "0004_vat_per_country")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
