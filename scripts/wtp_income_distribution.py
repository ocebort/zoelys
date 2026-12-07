import pandas as pd
import matplotlib.pyplot as plt
import seaborn as sns

survey_file_path = '/Users/ocebort/Downloads/Zoelys Premium Pet Care & Trust Survey (réponses)-2.xlsx'
df_survey = pd.read_excel(survey_file_path)

income_col = [c for c in df_survey.columns if 'revenu' in c.lower() or 'income' in c.lower()]
wtp_col = [c for c in df_survey.columns if 'spend extra money' in c.lower() or 'willing to pay' in c.lower() or 'prêt' in c.lower() or 'pay' in c.lower() or 'rate' in c.lower()]

if income_col and wtp_col:
    inc_c = income_col[0]
    wtp_c = wtp_col[0]

    # Map numeric scale values to clear legend labels
    wtp_labels = {
        1: '1 - Strongly Disagree',
        2: '2 - Disagree',
        3: '3 - Neutral',
        4: '4 - Agree',
        5: '5 - Strongly Agree',
    }

    # Optional logical ordering for income brackets
    income_order = [
        'Under $35,000',
        '$35,000 – $74,999',
        '$75,000 – $149,999',
        '$150,000 – $249,999',
        '$250,000 or higher',
    ]

    df_clean = df_survey[[inc_c, wtp_c]].dropna().copy()
    df_clean[wtp_c] = pd.to_numeric(df_clean[wtp_c], errors='coerce')
    df_clean = df_clean.dropna(subset=[wtp_c]).copy()
    df_clean[wtp_c] = df_clean[wtp_c].astype(int)

    ct_pct = pd.crosstab(df_clean[inc_c], df_clean[wtp_c], normalize='index') * 100

    # Reindex income rows in logical order (keeping any unexpected labels at the end)
    ordered_rows = [r for r in income_order if r in ct_pct.index] + [
        r for r in ct_pct.index if r not in income_order
    ]
    ct_pct = ct_pct.reindex(ordered_rows)

    # Order legend categories from 1 to 5 and rename with clear labels
    ordered_cols = [c for c in [1, 2, 3, 4, 5] if c in ct_pct.columns]
    ct_pct = ct_pct[ordered_cols].rename(columns=wtp_labels)

    plt.figure(figsize=(12, 6))
    sns.set_theme(style="whitegrid")
    ct_pct.plot(
        kind='bar',
        stacked=True,
        figsize=(12, 6),
        colormap='Blues',
        edgecolor='black',
        linewidth=0.5,
    )

    plt.title('Willingness-to-Pay Tier Distribution Across Income Brackets (N = 47)', fontsize=12, pad=15)
    plt.xlabel('Annual Household Income Bracket', fontsize=10)
    plt.ylabel('Percentage of Respondents (%)', fontsize=10)
    plt.legend(
        title='Willingness to Spend Extra (1–5 Scale)',
        bbox_to_anchor=(1.05, 1),
        loc='upper left',
    )
    plt.xticks(rotation=15, ha='right')
    plt.ylim(0, 100)
    plt.tight_layout()
    plt.savefig('wtp_categorical_distribution.png', dpi=300, bbox_inches='tight')
    print("Generated: wtp_categorical_distribution.png")
