import pandas as pd
import matplotlib.pyplot as plt

CSV_PATH = "/Users/ocebort/all_gig_platforms_reviews.csv"

df = pd.read_csv(CSV_PATH)
negative_reviews = df[df["rating"].isin([1, 2])].copy()
total_neg = len(negative_reviews)

keywords = {
    "Financial Trust & Service Billing": [
        "fee", "charge", "refund", "billing", "price", "expensive", "money", "cost", "pay"
    ],
    "Communication & Responsiveness": [
        "support", "customer service", "contact", "respond", "unresponsive", "phone", "call", "message", "reply"
    ],
    "Cancellation & Backup Failure": [
        "cancel", "cancelled", "backup", "last minute", "availability", "reliable", "no show"
    ],
    "Safety Incident & Pet Stress": [
        "safety", "vet", "emergency", "bite", "hurt", "stress", "sick", "danger", "injury"
    ],
}

# 1. Overall negative-review theme prevalence
theme_counts = {}
for theme, words in keywords.items():
    pattern = "|".join(words)
    matches = negative_reviews["review_text"].str.contains(pattern, case=False, na=False)
    theme_counts[theme] = int(matches.sum())

theme_df = pd.DataFrame(list(theme_counts.items()), columns=["Theme", "Count"])
theme_df["Share (%)"] = (theme_df["Count"] / total_neg) * 100 if total_neg > 0 else 0.0
theme_df_sorted = theme_df.sort_values(by="Share (%)", ascending=True)

# 2. Per-platform negative-review theme breakdown
platform_analysis = []
for platform in negative_reviews["target_platform"].dropna().unique():
    plat_neg = negative_reviews[negative_reviews["target_platform"] == platform]
    total_plat_neg = len(plat_neg)
    row = {"Platform": platform, "Total Negative Reviews": total_plat_neg}
    for theme, words in keywords.items():
        pattern = "|".join(words)
        count = int(plat_neg["review_text"].str.contains(pattern, case=False, na=False).sum())
        row[theme] = (count / total_plat_neg) * 100 if total_plat_neg > 0 else 0.0
    platform_analysis.append(row)

platform_df = pd.DataFrame(platform_analysis)

# 3. Terminal verification output
print(f"Total reviews (N): {len(df)}")
print(f"Total negative reviews (1-2 stars, n): {total_neg}\n")

print("-- Overall Negative Review Themes --")
print(theme_df.to_string(index=False, formatters={"Share (%)": lambda x: f"{x:.2f}%"}))

print("\n-- Per-Platform Negative Review Themes (%) --")
print(platform_df.round(2).to_string(index=False))

# 4. Plot Figure B5: Overall complaint themes (x-axis expanded to 62 so 50.4% isn't clipped)
fig, ax = plt.subplots(figsize=(10, 5))
bars = ax.barh(theme_df_sorted["Theme"], theme_df_sorted["Share (%)"], color="firebrick", alpha=0.85)
ax.set_title("Prevalence of Operational Failure Themes in Negative Reviews", fontsize=12, pad=15)
ax.set_xlabel("Share of Negative Reviews (%)", fontsize=10)
ax.set_xlim(0, 62)

for bar in bars:
    width = bar.get_width()
    ax.text(
        width + 0.8,
        bar.get_y() + bar.get_height() / 2,
        f"{width:.1f}%",
        va="center",
        fontsize=10,
        weight="bold",
    )

fig.tight_layout()
fig.savefig("complaint_themes_breakdown.png", dpi=300, bbox_inches="tight")
plt.close(fig)
print("\nGenerated: complaint_themes_breakdown.png")

# 5. Plot Figure B6: Stacked failure themes across competitor platforms
themes_list = list(keywords.keys())
color_palette = ["#1f4e78", "#418ab3", "#85c1e9", "#f2f4f4"]

ax_stack = platform_df.set_index("Platform")[themes_list].plot(
    kind="barh",
    stacked=True,
    figsize=(10, 6),
    color=color_palette,
    edgecolor="black",
    linewidth=0.5,
)
ax_stack.set_title("Distribution of Failure Themes Across Competitor Platforms (%)", fontsize=12, pad=15)
ax_stack.set_xlabel("Cumulative Percentage of Negative Reviews Mentioning Theme", fontsize=10)
ax_stack.set_ylabel("")
ax_stack.legend(title="Failure Themes", bbox_to_anchor=(1.05, 1), loc="upper left")

plt.tight_layout()
plt.savefig("platform_theme_breakdown_stacked.png", dpi=300, bbox_inches="tight")
plt.close()
print("Generated: platform_theme_breakdown_stacked.png")
