import re
from urllib.parse import quote_plus

import pandas as pd
import requests
import streamlit as st

API = "https://clinicaltrials.gov/api/v2/studies"
FEMALE = {"female", "females", "woman", "women"}
MALE = {"male", "males", "man", "men"}
RXNAV = "https://rxnav.nlm.nih.gov/REST"
PUBMED = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
# UK name -> US name used by the RxNorm drug name database
UK_TO_US = {"paracetamol": "acetaminophen", "salbutamol": "albuterol",
            "adrenaline": "epinephrine", "glyceryl trinitrate": "nitroglycerin"}
SPECIAL = r"renal|kidney|hepatic|liver|\bhiv\b|cancer|transplant"


def rxnav(path, **params):
    response = requests.get(f"{RXNAV}/{path}", params=params, timeout=30)
    response.raise_for_status()
    return response.json()


def related(rxcui, types):
    data = rxnav(f"rxcui/{rxcui}/related.json", tty=types)
    groups = data.get("relatedGroup", {}).get("conceptGroup", [])
    return [c for g in groups for c in g.get("conceptProperties", [])]


@st.cache_data(ttl=86400)
def find_names(typed):
    """Return every known name for a single-ingredient medicine, or None."""
    name = typed.lower()
    name = UK_TO_US.get(name, name)
    ids = rxnav("rxcui.json", name=name, search=2).get("idGroup", {}).get("rxnormId")
    if not ids:
        return None
    ingredients = related(ids[0], "IN")
    if len(ingredients) != 1:
        return None
    ingredient = ingredients[0]
    names = {ingredient["name"].lower()}
    names |= {uk for uk, us in UK_TO_US.items() if us in names}
    others = sorted(related(ingredient["rxcui"], "BN PIN"), key=lambda c: c["name"])
    for other in others[:40]:
        # Leave out brands that combine several medicines
        if other["tty"] == "PIN" or len(related(other["rxcui"], "IN")) == 1:
            names.add(other["name"].lower())
    return sorted(names)


def pubmed_count(names, condition):
    term = "(" + " OR ".join(f'"{n}"[tiab]' for n in names) + ")"
    term += ' AND "clinical trial"[pt]'
    if condition:
        term += f" AND ({condition})"
    response = requests.post(
        PUBMED, data={"db": "pubmed", "term": term, "retmode": "json"}, timeout=30)
    response.raise_for_status()
    return response.json()["esearchresult"]["count"], term


@st.cache_data(ttl=3600)
def fetch_trials(names, condition):
    """Completed or terminated trials with posted results."""
    params = {
        "query.intr": " OR ".join(f'"{n}"' for n in names),
        "filter.overallStatus": "COMPLETED|TERMINATED",
        "aggFilters": "results:with",
        "pageSize": 100,
    }
    if condition:
        params["query.cond"] = condition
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
    """Return (female, male, note). Numbers are None when unclear."""
    baseline = study.get("resultsSection", {}).get("baselineCharacteristicsModule", {})
    groups = baseline.get("groups", [])
    total = [g["id"] for g in groups if g.get("title", "").strip().lower() == "total"]
    if not total and len(groups) == 1:
        total = [groups[0]["id"]]
    if not total:
        return None, None, "Unclear: no total group"

    enrolled = None
    for denom in baseline.get("denoms", []):
        for c in denom.get("counts", []):
            if denom.get("units") == "Participants" and c.get("groupId") == total[0]:
                enrolled = int(c["value"]) if c.get("value", "").isdigit() else None

    measures = [m for m in baseline.get("measures", [])
                if re.search(r"\b(sex|gender)\b", m.get("title", ""), re.I)]
    # Read the standard "Sex: Female, Male" measure before any custom one
    measures.sort(key=lambda m: m.get("title") != "Sex: Female, Male")

    for measure in measures:
        unit = measure.get("unitOfMeasure", "").lower()
        if "percent" in unit or "%" in unit:
            continue
        if measure.get("paramType") not in ("COUNT_OF_PARTICIPANTS", "NUMBER"):
            continue
        counts = {"female": 0, "male": 0}
        found = False
        for group_class in measure.get("classes", []):
            for category in group_class.get("categories", []):
                label = (category.get("title") or group_class.get("title") or "")
                label = label.strip().lower()
                sex = "female" if label in FEMALE else "male" if label in MALE else None
                if not sex:
                    continue
                for m in category.get("measurements", []):
                    if m.get("groupId") == total[0] and m.get("value", "").isdigit():
                        counts[sex] += int(m["value"])
                        found = True
        added = sum(counts.values())
        if not found or added == 0 or (enrolled and added > enrolled):
            continue
        standard = measure.get("title") == "Sex: Female, Male"
        note = "Standard sex field" if standard else f"Check: from '{measure['title']}'"
        if enrolled and added < enrolled:
            note += f" ({enrolled - added} not counted)"
        return counts["female"], counts["male"], note
    return None, None, "Unclear: check manually"


def has_sex_breakdown(study):
    """Rough check for results reported by sex."""
    outcomes = study.get("resultsSection", {}).get("outcomeMeasuresModule", {})
    for outcome in outcomes.get("outcomeMeasures", []):
        text = f"{outcome.get('title', '')} {outcome.get('description', '')}"
        if re.search(r"\b(by|per) (sex|gender)\b", text, re.I):
            return True
        for group_class in outcome.get("classes", []):
            if group_class.get("title", "").strip().lower() in FEMALE | MALE:
                return True
    return False


def describe(study, names):
    protocol = study.get("protocolSection", {})
    ident = protocol.get("identificationModule", {})
    eligibility = protocol.get("eligibilityModule", {})
    criteria = eligibility.get("eligibilityCriteria", "")
    conditions = ", ".join(protocol.get("conditionsModule", {}).get("conditions", []))

    arms = protocol.get("armsInterventionsModule", {}).get("armGroups", [])
    roles = {a.get("type", "") for a in arms
             if any(n in " ".join(a.get("interventionNames", [])).lower() for n in names)}
    if "EXPERIMENTAL" in roles:
        role = "Tested"
    elif roles and all("COMPARATOR" in r for r in roles):
        role = "Comparator only"
    else:
        role = "Check"

    mentions = [name for name, pattern in {
        "pregnancy": r"pregnan",
        "breastfeeding": r"breast.?feed|lactat|nursing",
        "contraception/childbearing": r"contracept|child.?bearing",
        "menopause": r"menopaus",
    }.items() if re.search(pattern, criteria, re.I)]

    female, male, note = count_sexes(study)
    share = None if female is None else round(100 * female / (female + male), 1)
    phases = protocol.get("designModule", {}).get("phases", [])
    return {
        "Trial": ident.get("briefTitle", ""),
        "Conditions": conditions,
        "Phase": ", ".join(phases) or "Not stated",
        "Healthy volunteers": bool(eligibility.get("healthyVolunteers")),
        "Drug role": role,
        "Possible special group": bool(
            re.search(SPECIAL, f"{ident.get('briefTitle', '')} {conditions}", re.I)),
        "Open to": eligibility.get("sex", "UNKNOWN"),
        "Ages": f"{eligibility.get('minimumAge', '?')} to {eligibility.get('maximumAge', 'no limit')}",
        "Criteria mention": ", ".join(mentions),
        "Women": female,
        "Men": male,
        "% women": share,
        "Sex breakdown of results": "Possible" if has_sex_breakdown(study) else "None found",
        "Count note": note,
        "Link": f"https://clinicaltrials.gov/study/{ident.get('nctId', '')}",
    }


st.title("Who was in the trial?")
st.write("See who took part in trials of a medication. Always check the original records.")

drug = st.text_input("Medication (common, brand or pharmaceutical name)").strip()
extra = st.text_input("Other names to include, such as UK brands (comma separated)")
condition = st.text_input("Condition it treats (recommended)").strip()

if drug:
    try:
        with st.spinner("Finding the medicine's names..."):
            names = find_names(drug)
    except requests.RequestException:
        names = None
    if not names:
        names = [drug.lower()]
        st.warning(
            "Other names could not be looked up (unknown, combination medicine or "
            "service unavailable). Searching only what you typed. Try the generic name.")
    names = sorted(set(names) | {n.strip().lower() for n in extra.split(",") if n.strip()})
    st.caption("Searching for: " + ", ".join(names))

    try:
        with st.spinner("Searching ClinicalTrials.gov..."):
            studies = fetch_trials(names, condition)
    except requests.RequestException as error:
        st.error(f"The search failed. ({error})")
        st.stop()

    st.subheader("Other sources")
    try:
        count, term = pubmed_count(names, condition)
        st.markdown(f"[{count} clinical trial papers on PubMed]"
                    f"(https://pubmed.ncbi.nlm.nih.gov/?term={quote_plus(term)})")
    except (requests.RequestException, KeyError):
        st.write("PubMed could not be searched just now.")
    query = quote_plus(names[0] if len(names) == 1 else drug)
    st.markdown(
        f"Search by hand: [ISRCTN](https://www.isrctn.com/search?q={query}) and "
        f"[EU Clinical Trials Register]"
        f"(https://www.clinicaltrialsregister.eu/ctr-search/search?query={query})")
    st.subheader("ClinicalTrials.gov results")

    if not studies:
        st.warning("No trials with posted results found. Try another spelling.")
        st.stop()

    table = pd.DataFrame([describe(s, names) for s in studies])

    phases = st.multiselect("Phase (leave empty for all)", sorted(table["Phase"].unique()))
    if phases:
        table = table[table["Phase"].isin(phases)]
    if st.checkbox("Hide trials that accept healthy volunteers"):
        table = table[~table["Healthy volunteers"]]
    if st.checkbox("Hide possible special groups"):
        table = table[~table["Possible special group"]]
    if st.checkbox("Hide trials where the drug is only the comparator"):
        table = table[table["Drug role"] != "Comparator only"]

    counted = table.dropna(subset=["% women"])
    women, men = counted["Women"].sum(), counted["Men"].sum()
    if women + men:
        st.metric("Women among counted participants", f"{100 * women / (women + men):.1f}%")
    st.write(
        f"{len(counted)} of {len(table)} trials counted. "
        f"Female-only: {(counted['Men'] == 0).sum()}. "
        f"Male-only: {(counted['Women'] == 0).sum()}. "
        f"Need checking: {len(table) - len(counted)}."
    )
    st.dataframe(table, column_config={"Link": st.column_config.LinkColumn()}, hide_index=True)
    st.download_button("Download as CSV", table.to_csv(index=False), "trials.csv")
