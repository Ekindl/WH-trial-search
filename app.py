import pandas as pd
import requests
import streamlit as st

API = "https://clinicaltrials.gov/api/v2/studies"


@st.cache_data(ttl=3600)
def fetch_trials(drug):
    """Get completed trials with posted results that involve this drug."""
    params = {
        "query.intr": drug,
        "filter.overallStatus": "COMPLETED",
        "aggFilters": "results:with",
        "pageSize": 100,
    }
    studies = []
    while True:
        response = requests.get(API, params=params, timeout=30)
        response.raise_for_status()
        data = response.json()
        studies += data.get("studies", [])
        if not data.get("nextPageToken"):
            return studies
        params["pageToken"] = data["nextPageToken"]


def count_sexes(study):
    """Return (female, male) participant numbers, or None if not reported."""
    baseline = study.get("resultsSection", {}).get("baselineCharacteristicsModule", {})
    groups = baseline.get("groups", [])
    total_ids = [g["id"] for g in groups if g.get("title", "").lower() == "total"]
    if not total_ids and len(groups) == 1:
        total_ids = [groups[0]["id"]]
    if not total_ids:
        return None

    for measure in baseline.get("measures", []):
        if not measure.get("title", "").startswith("Sex"):
            continue
        if measure.get("paramType") not in ("COUNT_OF_PARTICIPANTS", "NUMBER"):
            continue
        counts = {"female": 0, "male": 0}
        found = False
        for group_class in measure.get("classes", []):
            for category in group_class.get("categories", []):
                sex = category.get("title", "").lower()
                if sex not in counts:
                    continue
                for m in category.get("measurements", []):
                    if m.get("groupId") == total_ids[0] and m.get("value", "").isdigit():
                        counts[sex] += int(m["value"])
                        found = True
        if found and sum(counts.values()) > 0:
            return counts["female"], counts["male"]
    return None


st.title("Who was in the trial?")
st.write("See how many women and men took part in trials of a medication.")

drug = st.text_input("Medication name (generic name works best)")

if drug:
    try:
        with st.spinner("Searching ClinicalTrials.gov..."):
            studies = fetch_trials(drug.strip())
    except requests.RequestException as error:
        st.error(f"The search failed. Check your connection and try again. ({error})")
        st.stop()

    rows = []
    skipped = 0
    for study in studies:
        protocol = study.get("protocolSection", {})
        allowed = protocol.get("eligibilityModule", {}).get("sex", "UNKNOWN")
        counts = count_sexes(study)
        if counts is None:
            skipped += 1
            continue
        female, male = counts
        trial_id = protocol["identificationModule"]["nctId"]
        rows.append({
            "Trial": protocol["identificationModule"].get("briefTitle", ""),
            "Open to": allowed,
            "Women": female,
            "Men": male,
            "% women": round(100 * female / (female + male), 1),
            "Link": f"https://clinicaltrials.gov/study/{trial_id}",
        })

    if not rows:
        st.warning("No trials with female and male numbers found. Try another spelling.")
        st.stop()

    table = pd.DataFrame(rows)
    mixed = table[table["Open to"] == "ALL"]
    women, men = mixed["Women"].sum(), mixed["Men"].sum()

    if women + men:
        st.metric("Women in trials open to all sexes", f"{100 * women / (women + men):.1f}%")
    st.write(
        f"Based on {len(mixed)} mixed-sex trials. "
        f"{len(table) - len(mixed)} other trials are listed but not in the percentage. "
        f"{skipped} trials had no usable sex numbers."
    )
    st.dataframe(table, column_config={"Link": st.column_config.LinkColumn()}, hide_index=True)
