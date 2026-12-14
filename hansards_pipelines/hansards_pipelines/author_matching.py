import re
import pandas as pd
from thefuzz import fuzz, process
import json
import ast
from functools import lru_cache
from hansards_pipelines.utils.author_history_utils import UNVERIFIED_DERIVED
from hansards_pipelines.utils.parliament_matching_utils import parliament_context, constituency_key, confirmed_membership_exclusions


def normalize_malaysian_name(name, remove_titles=True, standardize_spacing=True):
    """
    Normalize Malaysian politician names by handling titles, honorifics, and formatting issues.

    Parameters:
    -----------
    name : str
        The name to normalize
    remove_titles : bool, default=True
        Whether to remove honorific titles or keep them in standardized form
    standardize_spacing : bool, default=True
        Whether to standardize spacing in the name

    Returns:
    --------
    str
        Normalized name
    """
    if not name or pd.isna(name):
        return name

    # Convert to uppercase for processing
    name = name.upper().strip()

    # Define title patterns to handle
    titles = {
        # Royal and noble titles
        "royal": [
            "YANG DI-PERTUAN AGONG",
            "YANG DIPERTUAN AGONG",
            "YDP AGONG",
            "SULTAN",
            "RAJA",
            "TENGKU",
            "TUNKU",
            "YANG AMAT MULIA",
            "YANG MULIA",
            "YAMTUAN",
            "YANG TERAMAT MULIA",
            "YAM",
            "YTM",
            "YAMDIPERTUAN",
            "YAB DATUK SERI UTAMA",
            "YAB DATUK SERI",
            "YAB DATO SERI",
            "YB DATUK",
            "YB DATO",
            "YB",
            "YANG BERHORMAT",
        ],
        # Federal and state titles
        "federal": [
            "TUN",
            "TAN SRI",
            "PUAN SRI",
            "DATUK SERI",
            "DATUK SERI PANGLIMA",
            "DATUK SERI UTAMA",
            "DATO' SERI",
            "DATO SERI",
            "DATO SRI",
            "DATO'",
            "DATO",
            "DATUK",
            "DATIN SERI",
            "DATIN PADUKA",
            "DATIN",
            "TOH PUAN",
        ],
        # Religious titles
        "religious": [
            "TUAN HAJI",
            "HAJI",
            "HJ",
            "HAJJAH",
            "HJH",
            "USTAZ",
            "USTAZAH",
            "AL-HAFIZ",
            "HAFIZ",
            "MUFTI",
            "SHEIKH",
            "SYEIKH",
        ],
        # Historical Malay Hansards use Enche' where modern ones use Encik.
        "forms_of_address": ["PUAN", "TUAN", "ENCHE", "ENCIK", "CIK"],
        # Professional titles
        "professional": [
            "DR",
            "DR.",
            "DOKTOR",
            "PROFESOR",
            "PROF",
            "PROF.",
            "IR",
            "IR.",
            "INSINYUR",
            "ENGR",
            "ENGINEER",
        ],
        # Military and police titles
        "military": [
            "JENERAL",
            "JEN",
            "GENERAL",
            "LAKSAMANA",
            "LEFTENAN",
            "KAPTEN",
            "MEJAR",
            "KOLONEL",
            "KOMANDER",
            "ACP",
            "ASP",
            "DSP",
            "SAC",
            "DCP",
            "CP",
            "IGP",
        ],
        # Positions and roles
        # "position": [
        #     "MENTERI",
        #     "TIMBALAN MENTERI",
        #     "SETIAUSAHA",
        #     "PARLIMEN",
        #     "PENGERUSI",
        #     "SPEAKER",
        #     "TIMBALAN SPEAKER",
        #     "PERDANA MENTERI",
        #     "TIMBALAN PERDANA MENTERI",
        #     "KETUA MENTERI",
        #     "MENTERI BESAR",
        # ],
    }

    # Flatten the titles list for efficient processing
    all_titles = []
    for category, values in titles.items():
        if category != "forms_of_address":
            all_titles.extend(values)

    # Sort titles by length (descending) to ensure longer titles are matched first
    all_titles.sort(key=len, reverse=True)

    # Name components
    name_components = {
        "connectors": [
            "BIN",
            "BINTI",
            "B.",
            "BT.",
            "BT",
            "ANAK",
            "A/L",
            "A/P",
            "S/O",
            "D/O",
        ],
        "ignored": ["AND", "&", "@"],
    }

    # Create a working copy
    normalized_name = name

    # First pass: Remove quotes and standardize spacing
    normalized_name = normalized_name.replace('"', "").replace("'", "").replace("’", "")
    if standardize_spacing:
        # Replace multiple spaces with a single space
        normalized_name = " ".join(normalized_name.split())

    # Second pass: Remove or mark titles if requested
    if remove_titles:
        # Historical office labels can leave extra opening brackets around
        # the extracted person's name. Keep balanced parenthetical notes.
        while normalized_name[:1] in ("(", "["):
            opening = normalized_name[0]
            closing = ")" if opening == "(" else "]"
            if normalized_name.count(opening) <= normalized_name.count(closing):
                break
            normalized_name = normalized_name[1:].lstrip()

        for title in all_titles:
            # Add word boundaries to avoid partial matches
            pattern = r"(?i)(\b" + title + r"\b)"
            # Remove the title
            normalized_name = re.sub(pattern, "", normalized_name)

        # Forms of address belong before the person's name. Preserve these
        # words inside historical name spellings, and allow stacked prefixes.
        forms = "|".join(re.escape(title) for title in titles["forms_of_address"])
        normalized_name = re.sub(
            r"^[\s.,]*(?:(?:" + forms + r")\b[\s.,\-–—]*)+", "", normalized_name
        )

        # Remove parenthesized content (often contains titles or alternate names)
        normalized_name = re.sub(r"\([^)]*\)", "", normalized_name)

        # Clean up any resulting multiple spaces
        if standardize_spacing:
            normalized_name = " ".join(normalized_name.split())
    else:
        # Option to standardize titles instead of removing them
        # Implementation would go here
        pass

    # Third pass: Handle special cases
    # Replace apostrophes in names like "Mu'adz" consistently
    normalized_name = re.sub(r"(\w)\'(\w)", r"\1\2", normalized_name)

    # Final cleanup
    normalized_name = normalized_name.strip()

    # Fix repeat words that might appear after title removal
    words = normalized_name.split()
    unique_words = []
    for word in words:
        if not unique_words or word != unique_words[-1]:
            unique_words.append(word)
    normalized_name = " ".join(unique_words)
    
    # Remove standalone punctuation tokens (e.g., leading/trailing dots, commas)
    # This handles cases like ". MAHATHIR" or "MAHATHIR ."
    cleaned_words = []
    for word in normalized_name.split():
        # Strip leading/trailing punctuation from each word
        cleaned_word = word.strip('.,;:!?-–—')
        # Only keep non-empty words that aren't pure punctuation
        if cleaned_word and not all(c in '.,;:!?-–—()[]{}' for c in cleaned_word):
            cleaned_words.append(cleaned_word)
    normalized_name = " ".join(cleaned_words)

    return normalized_name


def calculate_name_specificity_score(input_name, candidate_name):
    """
    Calculate a specificity score to prefer more complete name matches.
    Helps distinguish cases like "Abdul Razak" vs "Najib bin Abdul Razak".
    
    Returns an integer adjustment score (bonus or penalty), typically in the
    range -10 to +5, to add to the fuzzy match score.
    """
    # Handle None or NaN values
    if not input_name or pd.isna(input_name) or not candidate_name or pd.isna(candidate_name):
        return 0
    
    # Ensure strings
    input_name = str(input_name)
    candidate_name = str(candidate_name)
    
    input_parts = set(input_name.upper().split())
    candidate_parts = set(candidate_name.upper().split())
    
    # If all input parts are in candidate but candidate has more, it's less specific
    if input_parts.issubset(candidate_parts):
        extra_parts = len(candidate_parts - input_parts)
        if extra_parts > 0:
            # Penalize matches where the candidate has many extra words
            # This helps prevent "Abdul Razak" matching "Najib bin Abdul Razak"
            return -5 * min(extra_parts, 2)
    
    # If candidate parts are subset of input, give bonus
    if candidate_parts.issubset(input_parts):
        return 5
    
    # Calculate overlap ratio
    overlap = len(input_parts & candidate_parts)
    max_parts = max(len(input_parts), len(candidate_parts))
    if max_parts > 0:
        overlap_ratio = overlap / max_parts
        # Prefer matches with higher overlap
        if overlap_ratio > 0.8:
            return 3
    
    return 0


def preprocess_names_for_matching(df, name_column, output_column=None):
    """
    Preprocess a column of names in a dataframe for better matching

    Parameters:
    -----------
    df : pandas.DataFrame
        The dataframe containing names
    name_column : str
        The column containing names
    output_column : str, optional
        Column to store normalized names. If None, overwrites the input column.

    Returns:
    --------
    pandas.DataFrame
        DataFrame with normalized names
    """
    if output_column is None:
        output_column = name_column + "_normalized"

    # Copy the dataframe to avoid modifying the original
    result_df = df.copy()

    # Apply normalization to all names
    result_df[output_column] = result_df[name_column].apply(
        lambda x: normalize_malaysian_name(x) if not pd.isna(x) else x
    )

    return result_df


def prepare_author_name_choices(author_df, author_alias_df=None):
    """Expand internal matching choices while retaining each canonical author ID.

    Does not mutate either input. Alias dates are never used as service periods.
    """
    if author_alias_df is None or author_alias_df.empty:
        return author_df
    aliases = author_alias_df[['author_id', 'name']].copy()
    if aliases['author_id'].isna().any() or not aliases['author_id'].isin(author_df['new_author_id']).all():
        raise ValueError('Alias references an unknown author')
    if aliases['name'].map(lambda value: not isinstance(value, str) or not value.strip()).any():
        raise ValueError('Alias name must be nonempty text')
    aliases = aliases.rename(columns={'author_id': 'new_author_id'})
    aliases = aliases.merge(author_df.drop(columns=['name', 'name_norm', 'name_up'], errors='ignore'),
                            on='new_author_id', how='inner', validate='many_to_one')
    aliases = preprocess_names_for_matching(aliases, 'name', 'name_norm')
    aliases['name_up'] = aliases['name_norm'].str.upper()
    return pd.concat([author_df, aliases], ignore_index=True).drop_duplicates(
        subset=['new_author_id', 'name_up'])


def _uncached_enhanced_match_names(
    name, clean_names_list, scorer=fuzz.token_sort_ratio, threshold=85, limit=5, enforce_first_token=True,
    log_unmatched=True,
):
    """
    Function to match a name to a list of names with enhanced scoring.
    Returns all matches above threshold for better disambiguation.
    """
    # Skip empty strings
    if not name or pd.isna(name) or name.strip() == "":
        return []

    if enforce_first_token:
        first = name.split()[0]
        clean_names_list = [candidate for candidate in clean_names_list
                            if candidate and candidate.split() and candidate.split()[0] == first]

    # Get all matches
    matches = process.extract(name, clean_names_list, scorer=scorer, limit=limit)
    
    # Adjust scores based on name specificity to better handle father/son cases
    adjusted_matches = []
    for match, score in matches:
        # Skip None or empty matches
        if not match or pd.isna(match):
            continue
        # Add specificity adjustment
        specificity_bonus = calculate_name_specificity_score(name, match)
        if enforce_first_token:
            try:
                if name.split()[0] != match.split()[0]:
                    continue  # strongly prefer matches with the same first name e.g ANWAR BIN IBRAHIM vs AHMAD BIN IBRAHIM is not a good match, so we skip it entirely.
            except:
                continue # in case of any issues with splitting (e.g., empty strings), we skip the match
        adjusted_score = min(100, max(0, score + specificity_bonus))
        adjusted_matches.append((match, adjusted_score))
    
    # Re-sort by adjusted score
    adjusted_matches.sort(key=lambda x: x[1], reverse=True)

    # Detect ambiguous matches (top candidates too similar)
    if len(adjusted_matches) >= 2:
        top_score = adjusted_matches[0][1]
        second_score = adjusted_matches[1][1]

        # Check if top 2 matches are very close in score, if so, consider it ambiguous and return empty to avoid incorrect matches
        if top_score - second_score < 3:
            return []
    
    # Filter by threshold
    valid_matches = [(match, score) for match, score in adjusted_matches if score >= threshold]
    
    if not valid_matches:
        # Log unmatched names for review
        best_match = matches[0] if matches else None
        if best_match and log_unmatched:
            with open("unmatched_names.json", "a+", encoding="utf-8") as f:
                # Ensure we maintain a valid JSON array of unmatched names
                f.seek(0)
                try:
                    existing_data = json.load(f)
                    if not isinstance(existing_data, list):
                        existing_data = [existing_data]
                except json.JSONDecodeError:
                    existing_data = []
                existing_data.append(
                    {"name": name, "matched_with": best_match[0], "score": best_match[1]}
                )
                f.seek(0)
                f.truncate()
                json.dump(existing_data, f, indent=4)
        return []
    
    return valid_matches


@lru_cache(maxsize=16)
def _shared_name_choices(choices):
    # Reuse one immutable choice tuple across cached queries for this source.
    return choices


@lru_cache(maxsize=20000)
def _cached_name_matches(name, choices, scorer, threshold, limit, enforce_first_token):
    return tuple(_uncached_enhanced_match_names(
        name, choices, scorer=scorer, threshold=threshold, limit=limit,
        enforce_first_token=enforce_first_token, log_unmatched=False))


def enhanced_match_names(
    name, clean_names_list, scorer=fuzz.token_sort_ratio, threshold=85, limit=5,
    enforce_first_token=True, log_unmatched=True,
):
    if not log_unmatched:
        choices = _shared_name_choices(tuple(clean_names_list))
        return list(_cached_name_matches(name, choices, scorer, threshold, limit, enforce_first_token))
    return _uncached_enhanced_match_names(
        name, clean_names_list, scorer=scorer, threshold=threshold, limit=limit,
        enforce_first_token=enforce_first_token, log_unmatched=True)


def _is_temporally_valid(author_id, speech_dates, author_hist_df):
    """Check if any speech date falls within author's active period"""
    author_history = author_hist_df[author_hist_df["new_author_id"] == author_id]
    if author_history.empty:
        return False
    
    for speech_date in speech_dates:
        # Check if speech_date falls within any history record's date range
        for _, hist_row in author_history.iterrows():
            if str(hist_row.get('exec_posts')) == UNVERIFIED_DERIVED:
                continue
            start_date, end_date = hist_row["start_date"], hist_row["end_date"]
            if pd.notna(start_date):
                if pd.isna(end_date) and speech_date >= start_date:
                    return True
                elif pd.notna(end_date) and start_date <= speech_date <= end_date:
                    return True
    return False


def abbreviated_given_name_candidates(name, author_df):
    """Expand leading MOHD only when the entire remaining name agrees.

    Keep all owners so a collision remains ambiguous instead of using the first
    row. Full spellings are not generally interchangeable with one another.
    """
    spellings = {'MOHD', 'MOHAMED', 'MOHAMAD', 'MOHAMMAD', 'MUHAMMAD', 'MUHAMAD'}
    parts = str(name).split()
    if len(parts) < 2 or parts[0] not in spellings:
        return set()
    candidates = set()
    has_abbreviation = parts[0] == 'MOHD'
    for row in author_df[['new_author_id', 'name_up']].itertuples(index=False):
        candidate = str(row.name_up).split()
        if candidate and candidate[0] in spellings and candidate[1:] == parts[1:]:
            candidates.add(row.new_author_id)
            has_abbreviation |= candidate[0] == 'MOHD'
    return candidates if has_abbreviation else set()


def _anchored_name_key(value):
    # Compare personal names with optional whole-word family connectors.
    # Keep source/canonical names and constituency text unchanged.
    return ' '.join(token for token in re.findall(r'[^\W\d_]+', str(value).upper())
                    if token not in {'BIN', 'BINTI', 'IBNI', 'ANAK'})


def build_anchored_name_index(author_df):
    index = {}
    for row in author_df[['new_author_id', 'name_up']].itertuples(index=False):
        parts = _anchored_name_key(row.name_up).split()
        for length in range(2, len(parts) + 1):
            index.setdefault(' '.join(parts[:length]), set()).add(row.new_author_id)
    return index


def anchored_name_candidates(name, author_df, index=None):
    """A shortened name starts at the person's first name, never a patronymic.

    The caller must validate service dates and retain multiple active owners.
    """
    index = build_anchored_name_index(author_df) if index is None else index
    return index.get(_anchored_name_key(name), set())


def _strong_named_identity(name, owner, author_df, name_index):
    """Distinguish structural name evidence from a fuzzy spelling score.

    Used only when a named office label conflicts with its dated holder.
    Ordinary name matching and its temporal checks remain unchanged.
    """
    key = _anchored_name_key(name)
    names = author_df[['new_author_id', 'name_up']]
    canonical = names.loc[names.new_author_id == owner, 'name_up']
    if any(_anchored_name_key(value) == key for value in canonical):
        return True
    if owner in anchored_name_candidates(name, author_df, name_index):
        return True
    if owner in abbreviated_given_name_candidates(name, author_df):
        return True

    # A source can omit an internal initial, e.g. JEFFREY G KITINGAN.
    # Retain the first and last tokens, and require a unique canonical owner.
    def without_internal_initials(value):
        parts = _anchored_name_key(value).split()
        if len(parts) < 2:
            return ()
        return tuple([parts[0], *(p for p in parts[1:-1] if len(p) > 1), parts[-1]])

    reduced = without_internal_initials(name)
    if not reduced:
        return False
    candidates = {row.new_author_id for row in names.itertuples(index=False)
                  if without_internal_initials(row.name_up) == reduced}
    return candidates == {owner}


def match_by_name(speech_df, author_df, author_hist_df=None, column_name="name", threshold=70,
                  log_unmatched=True, name_index=None, preferred_author_ids=None, confirmed_inactive_ids=None):
    """Match speech records to authors by name with temporal validation"""

    confirmed = (author_hist_df.loc[~author_hist_df.exec_posts.isin(
        ['derived_years_mentioned', UNVERIFIED_DERIVED])]
        if author_hist_df is not None else None)

    def choose_owner(owners, candidates=None):
        candidates = owners if candidates is None else candidates
        official = candidates & (preferred_author_ids or set())
        if len(official) == 1:
            if official & (confirmed_inactive_ids or set()):
                return None
            # PRU membership independently validates identity. Derived history
            # dates are observations/placeholders, not service boundaries.
            return next(iter(official))
        pool = official if official else candidates
        if len(pool) > 1:
            # A derived interval cannot eliminate a same-name person or break
            # a tie. Require a unique, independently dated candidate.
            precise = {owner for owner in pool if confirmed is not None and not speech_dates.empty
                       and _is_temporally_valid(owner, speech_dates, confirmed)}
            return next(iter(precise)) if len(precise) == 1 else None
        return next(iter(owners)) if len(owners) == 1 else None

    matches = {}
    name_index = build_anchored_name_index(author_df) if name_index is None else name_index

    # Build candidate list ONCE
    clean_author_names = [
        n for n in author_df["name_up"].unique() if n and not pd.isna(n)
    ]

    for name in speech_df[column_name].dropna().unique():

        name_speeches = speech_df[speech_df[column_name] == name]
        speech_dates = (
            name_speeches["date"].dropna()
            if "date" in name_speeches.columns
            else pd.Series()
        )

        # Retain every owner of an exact spelling, including one-word aliases.
        explicit = set(author_df.loc[author_df['name_up'] == name, 'new_author_id'])
        anchored = anchored_name_candidates(name, author_df, name_index) | explicit
        if anchored:
            active = {owner for owner in anchored if author_hist_df is None or speech_dates.empty
                      or _is_temporally_valid(owner, speech_dates, author_hist_df)}
            matches[name] = choose_owner(active, anchored)
            continue

        abbreviated = abbreviated_given_name_candidates(name, author_df)
        if abbreviated:
            # This exact remainder is stronger evidence than a fuzzy name.
            # Multiple owners must stay unmatched, even with a high score.
            active = {owner for owner in abbreviated if (
                author_hist_df is None or speech_dates.empty or
                _is_temporally_valid(owner, speech_dates, author_hist_df))}
            matches[name] = choose_owner(active, abbreviated)
            continue

        match_results = enhanced_match_names(
            name, clean_author_names, threshold=threshold, limit=5, enforce_first_token=True,
            log_unmatched=log_unmatched,
        )
        
        if not match_results:
            matches[name] = None
            continue
            
        # Collect all potential author matches with their scores
        candidate_authors = [
            (author["new_author_id"], score, matched_name)
            for matched_name, score in match_results
            for _, author in author_df[author_df["name_up"] == matched_name].iterrows()
        ]
        
        if not candidate_authors:
            matches[name] = None
            continue
        
        # Official membership can validate the strongest name candidates even
        # when none of their inferred history ranges covers this speech.
        strongest_score = max(score for _, score, _ in candidate_authors)
        strongest = {owner for owner, score, _ in candidate_authors if score == strongest_score}
        if strongest & (preferred_author_ids or set()):
            matches[name] = choose_owner(set(), strongest)
            continue

        # Apply temporal validation if we have date data
        if author_hist_df is not None and not speech_dates.empty:
            valid_temporal_matches = [
                (author_id, score, matched_name)
                for author_id, score, matched_name in candidate_authors
                if _is_temporally_valid(author_id, speech_dates, author_hist_df)
            ]
            # If temporal validation is applicable but no valid matches found, leave blank
            if not valid_temporal_matches:
                matches[name] = None
                continue
            candidates_to_use = valid_temporal_matches
        else:
            # No temporal validation possible, use all candidates
            candidates_to_use = candidate_authors
        
        # Select best match by score
        best_score = max(candidate[1] for candidate in candidates_to_use)
        owners = {candidate[0] for candidate in candidates_to_use if candidate[1] == best_score}
        matches[name] = choose_owner(owners, {owner for owner, score, _ in candidate_authors if score >= best_score})

    return matches


def match_by_constituency(speech_df, author_hist_df, column_name, threshold=70, log_unmatched=True, parliament_by_area=None):
    """Match speech records to authors by constituency"""
    constituency_matches = {}

    for constituency in speech_df[column_name].dropna().unique():
        # Skip if it doesn't look like a constituency (e.g., is a title or position)
        if any(
            title in constituency.lower()
            for title in ["menteri", "tuan", "puan", "dato", "datuk", "speaker"]
        ):
            constituency_matches[constituency] = None
            continue

        # Filter out None/NaN values from constituency areas
        clean_areas = [a for a in author_hist_df["area_up"].unique() if a and not pd.isna(a)]
        match_results = enhanced_match_names(
            constituency, clean_areas, threshold=threshold, limit=3, enforce_first_token=False,
            log_unmatched=log_unmatched,
        )
        if match_results:
            # Take the best match
            match, score = match_results[0]
            matched_records = author_hist_df[author_hist_df["area_up"] == match]
            if parliament_by_area is not None:
                dates = speech_df.loc[speech_df[column_name] == constituency, 'date'].dropna().unique()
                for day in dates:
                    matched_records = matched_records.loc[
                        matched_records.start_date.le(day) &
                        (matched_records.end_date.isna() | matched_records.end_date.ge(day))]
                preferred = parliament_by_area.get(constituency_key(match), set())
                supported = matched_records.loc[matched_records.new_author_id.isin(preferred)]
                if preferred:
                    matched_records = supported
                # An undated PRU cannot disambiguate two holders of the same
                # constituency when both have eligible dated history.
                if matched_records.new_author_id.nunique() != 1:
                    constituency_matches[constituency] = None
                    continue
            if not matched_records.empty:
                # Get the most recent record if multiple matches (MPs may change over time)
                # Assuming there's a date field to sort by
                matched_records = matched_records.sort_values(
                    "end_date", ascending=False
                )
                constituency_matches[constituency] = matched_records.iloc[0][
                    "record_id"
                ]
            else:
                constituency_matches[constituency] = None
        else:
            constituency_matches[constituency] = None

    return constituency_matches


def author_period_lookup(author_hist_df):

    author_periods = {}
    for _, row in author_hist_df.iterrows():
        author_id = row["record_id"]
        if author_id not in author_periods:
            author_periods[author_id] = []
        author_periods[author_id].append((row["start_date"], row["end_date"]))

    return author_periods


def apply_matches_with_date_context(
    speech_df,
    author_hist_df,
    name_matches_a,
    name_matches_b,
    constituency_matches_a,
    constituency_matches_b,
    position_matches_a,
    position_matches_b,
    author_periods,
    ah_to_author_id,
    context,
):
    """Apply matches with date context using vectorized operations for better performance"""
    # Create result DataFrame to avoid modifying the original
    result_df = speech_df.copy()

    # Apply name matches (vectorized operations)
    result_df["author_a_id"] = result_df["author_a_up"].map(name_matches_a)
    result_df["author_b_id"] = result_df["author_b_up"].map(name_matches_b)

    # Apply constituency matches (vectorized operations)
    result_df["constituency_a_id"] = result_df["author_a_up"].map(
        constituency_matches_a
    )
    result_df["constituency_b_id"] = result_df["author_b_up"].map(
        constituency_matches_b
    )

    # Apply position matches (vectorized operations)
    result_df["position_a_id"] = result_df["author_a_up"].map(position_matches_a)
    result_df["position_b_id"] = result_df["author_b_up"].map(position_matches_b)

    # Ensure ID columns are object dtype so assigning None doesn't trigger dtype warnings
    id_columns = [
        "author_a_id",
        "author_b_id",
        "constituency_a_id",
        "constituency_b_id",
        "position_a_id",
        "position_b_id",
    ]
    for col in id_columns:
        result_df[col] = result_df[col].astype("object")

    # Date-based verification (vectorized approach)
    if "date" in result_df.columns:

        # Function to check if a date falls within any period for an author
        def is_date_valid(author_id, date):
            if pd.isna(date) or author_id is None or author_id not in author_periods:
                return False

            for start_date, end_date in author_periods[author_id]:
                # If start_date is null, skip this period
                if pd.isna(start_date):
                    continue

                # If end_date is null, it means the term is still active
                # So any date after start_date is valid
                if pd.isna(end_date):
                    if date >= start_date:
                        return True
                # Normal case where both start and end dates exist
                elif start_date <= date <= end_date:
                    return True
            return False

        # Vectorize the date validation (still creating a helper function for clarity)
        def validate_date_vectorized(df, context):
            # Add validation for position matches
            valid_position_a_mask = df.apply(
                lambda row: (
                    is_date_valid(row["position_a_id"], row["date"])
                    if not pd.isna(row["position_a_id"])
                    else False
                ),
                axis=1,
            )

            valid_position_b_mask = df.apply(
                lambda row: (
                    is_date_valid(row["position_b_id"], row["date"])
                    if not pd.isna(row["position_b_id"])
                    else False
                ),
                axis=1,
            )

            context.log.info(f"Valid position a: {valid_position_a_mask.sum()}")
            context.log.info(f"Valid position b: {valid_position_b_mask.sum()}")

            # Apply masks to set invalid matches to None
            df.loc[~valid_position_a_mask, "position_a_id"] = None
            df.loc[~valid_position_b_mask, "position_b_id"] = None

            for column in ("constituency_a_id", "constituency_b_id"):
                valid = df.apply(
                    lambda row: is_date_valid(row[column], row["date"])
                    if pd.notna(row[column]) else False,
                    axis=1,
                )
                df.loc[~valid, column] = None

            return df

        # Apply the vectorized date validation
        result_df = validate_date_vectorized(result_df, context)

    # Combine matches using vectorized operations with priority order:
    # 1. author_a_id or author_b_id (name matches)
    # 2. constituency_a_id or constituency_b_id (constituency matches)
    # 3. position_a_id or position_b_id (position matches)

    # Start with name matches
    result_df["author_id"] = result_df["author_a_id"].combine_first(
        result_df["author_b_id"]
    ).astype("object")
    context.log.info(
        f"Name matches: {(~result_df['author_id'].isna()).sum()}/{len(result_df)}"
    )

    # map author_id to new_author_id
    result_df["constituency_a_author_id"] = result_df["constituency_a_id"].map(
        ah_to_author_id
    )
    result_df["constituency_b_author_id"] = result_df["constituency_b_id"].map(
        ah_to_author_id
    )
    result_df["position_a_author_id"] = result_df["position_a_id"].map(ah_to_author_id)
    result_df["position_b_author_id"] = result_df["position_b_id"].map(ah_to_author_id)

    # Use constituency matches as fallback where author_id is null
    null_mask = result_df["author_id"].isna()
    context.log.info(f"Null authors: {null_mask.sum()}/{len(result_df)}")
    result_df.loc[null_mask, "author_id"] = result_df.loc[
        null_mask, "constituency_a_author_id"
    ]
    context.log.info(
        f"Constituency A matches: {(~result_df['author_id'].isna()).sum()}/{len(result_df)}"
    )

    still_null_mask = result_df["author_id"].isna()
    context.log.info(f"Still null authors: {still_null_mask.sum()}/{len(result_df)}")
    result_df.loc[still_null_mask, "author_id"] = result_df.loc[
        still_null_mask, "constituency_b_author_id"
    ]
    context.log.info(
        f"Constituency B matches: {(~result_df['author_id'].isna()).sum()}/{len(result_df)}"
    )

    # Use position matches as a final fallback
    still_null_mask = result_df["author_id"].isna()
    context.log.info(f"Still null authors: {still_null_mask.sum()}/{len(result_df)}")
    result_df.loc[still_null_mask, "author_id"] = result_df.loc[
        still_null_mask, "position_a_author_id"
    ]
    context.log.info(
        f"Position A matches: {(~result_df['author_id'].isna()).sum()}/{len(result_df)}"
    )
    still_null_mask = result_df["author_id"].isna()
    context.log.info(f"Still null authors: {still_null_mask.sum()}/{len(result_df)}")
    result_df.loc[still_null_mask, "author_id"] = result_df.loc[
        still_null_mask, "position_b_author_id"
    ]
    context.log.info(
        f"Position B matches: {(~result_df['author_id'].isna()).sum()}/{len(result_df)}"
    )

    # Fill remaining NAs with 'NO MATCH'
    result_df["author_id"] = result_df["author_id"].fillna("NO MATCH")

    return result_df


# position/jawatan matching
def _recorded_positions(value):
    """Split portfolios only where a delimiter introduces another office."""
    if isinstance(value, str):
        try:
            parsed = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            parsed = value
        values = parsed if isinstance(parsed, (list, tuple)) else [value]
    elif isinstance(value, (list, tuple)):
        values = value
    elif value is None or pd.isna(value):
        return []
    else:
        values = [str(value)]
    values = [item for item in values if isinstance(item, str) and item.strip()]
    office = r'(?:(?:TIMBALAN\s+)?(?:PERDANA\s+)?MENTERI|(?:DEPUTY\s+)?(?:PRIME\s+)?MINISTER)\b'
    positions = []
    for item in values:
        if not item:
            continue
        positions.extend(re.split(
            r'(?:,\s*|\s+(?:DAN|AND)\s+)(?=' + office + ')',
            str(item).upper()))
    # Retain the full recorded title as well as separate portfolios so labels
    # that already matched a combined office continue to work.
    originals = [str(item).strip().upper() for item in values if item]
    return list(dict.fromkeys(
        position.strip() for position in originals + positions if position.strip()))


def match_position_to_author(author_hist_df):
    """Index each independently recorded office with its holder and dates."""
    position_to_author = {}
    for _, row in author_hist_df.iterrows():
        post = row.get('exec_posts')
        if isinstance(post, str) and post in ('derived_years_mentioned', UNVERIFIED_DERIVED):
            continue
        for field in ('exec_posts', 'service_posts'):
            for position in _recorded_positions(row.get(field)):
                position_to_author.setdefault(position, []).append({
                    'author_id': row['record_id'], 'owner_id': row['new_author_id'],
                    'start_date': row.get('start_date'), 'end_date': row.get('end_date'),
                })
    return position_to_author


def _position_key(position):
    # Formatting differences are harmless; missing departments and office
    # qualifiers are not. Do not fuzzily equate unrelated ministerial titles.
    key = ' '.join(re.findall(r'\w+', str(position).upper()))
    key = re.sub(r'^THE ', '', key)
    # Whole-title translations only: qualifiers such as deputy must survive.
    return {
        'MINISTER OF DEFENCE': 'MENTERI PERTAHANAN',
        'MINISTER OF DEFENSE': 'MENTERI PERTAHANAN',
        'DEPUTY MINISTER OF DEFENCE': 'TIMBALAN MENTERI PERTAHANAN',
        'DEPUTY MINISTER OF DEFENSE': 'TIMBALAN MENTERI PERTAHANAN',
        'PRIME MINISTER': 'PERDANA MENTERI',
        'THE PRIME MINISTER': 'PERDANA MENTERI',
        'DEPUTY PRIME MINISTER': 'TIMBALAN PERDANA MENTERI',
        'THE DEPUTY PRIME MINISTER': 'TIMBALAN PERDANA MENTERI',
    }.get(key, key)


def match_author_by_position(
    speech_df, position_to_author, column_name, date_column=None, threshold=70
):
    """
    Match author_a values to positions and find corresponding authors

    Parameters:
    -----------
    speech_df : pandas.DataFrame
        DataFrame with author_a_up column containing positions
    position_to_author : dict
        Mapping from positions to author IDs
    date_column : str, optional
        Column name containing speech date for temporal verification
    threshold : int, default=70
        Retained for caller compatibility. Office matching is normalized exact.

    Returns:
    --------
    dict
        Dictionary mapping author_a values to author IDs
    """
    position_matches = {}
    normalized_positions = {}
    for position, holders in position_to_author.items():
        normalized_positions.setdefault(_position_key(position), []).extend(holders)

    def choose_history(matches, position):
        # Select the office holder at the speech date, not the latest person
        # ever to hold that position. A sitting normally has one unique date.
        dates = (speech_df.loc[speech_df[column_name] == position, date_column].dropna().unique()
                 if date_column and date_column in speech_df else [])
        if len(dates):
            matches = [m for m in matches if pd.notna(m['start_date']) and all(
                m['start_date'] <= d and (pd.isna(m['end_date']) or d <= m['end_date'])
                for d in dates)]
        if not matches or len({m.get('owner_id',m['author_id']) for m in matches}) != 1:
            return None
        matches = sorted(matches, key=lambda m: (
            m['start_date'] if pd.notna(m['start_date']) else pd.Timestamp.min,
            -m['author_id']), reverse=True)
        return matches[0]['author_id']

    # For each unique position in column_name
    for position in speech_df[column_name].dropna().unique():
        key = _position_key(position)
        matches = normalized_positions.get(key, [])
        # An unspecified minister or member does not name a unique office.
        if key in {'MENTERI', 'MINISTER', 'AHLI', 'MEMBER'}:
            matches = []
        position_matches[position] = choose_history(matches, position)

    return position_matches


def apply_position_matches_to_speeches(
    speech_df, position_matches, column_name, date_column=None
):
    """
    Apply position matches to speech dataframe

    Parameters:
    -----------
    speech_df : pandas.DataFrame
        DataFrame with author_a and author_b columns
    position_matches : dict
        Mapping from positions to author IDs
    date_column : str, optional
        Column with speech dates for temporal verification

    Returns:
    --------
    pandas.DataFrame
        DataFrame with position matches applied
    """
    result_df = speech_df.copy()

    # Create position match column
    result_df["position_match_id"] = None

    # Apply matches
    for idx, row in result_df.iterrows():
        if pd.notna(row[column_name]) and row[column_name] in position_matches:
            # If we have a date, verify the match is temporally valid
            if (
                date_column
                and pd.notna(row[date_column])
                and isinstance(position_matches[row[column_name]], dict)
            ):
                match_info = position_matches[row[column_name]]
                if (
                    pd.isna(match_info["start_date"])
                    or pd.isna(match_info["end_date"])
                    or (
                        match_info["start_date"]
                        <= row[date_column]
                        <= match_info["end_date"]
                    )
                ):
                    result_df.at[idx, "position_match_id"] = match_info["author_id"]
            else:
                # No date verification needed
                result_df.at[idx, "position_match_id"] = position_matches[
                    row[column_name]
                ]

    return result_df


def _add_parliament_positions(positions, claims, history, day):
    """Undated official offices are a fallback to active, precisely dated ones."""
    if claims.empty or pd.isna(day):
        return positions
    day = pd.Timestamp(day)
    combined = {title: list(holders) for title, holders in positions.items()}
    precise_keys = {_position_key(title) for title, holders in positions.items()
                    if any(pd.notna(h['start_date']) and h['start_date'] <= day
                           and (pd.isna(h['end_date']) or day <= h['end_date']) for h in holders)}
    active = history.loc[history.start_date.le(day) & (history.end_date.isna() | history.end_date.ge(day))].copy()
    active['_derived'] = active.exec_posts.eq('derived_years_mentioned')
    active = active.sort_values(['_derived', 'start_date', 'record_id'], ascending=[True, False, True])
    records = active.drop_duplicates('new_author_id').set_index('new_author_id')['record_id'].to_dict()
    for row in claims.itertuples(index=False):
        for title in _recorded_positions(row.role):
            key = _position_key(title)
            if (key in precise_keys or row.author_id not in records
                    or not re.search(r'\b(?:MENTERI|MINISTER|SPEAKER|SETIAUSAHA|SECRETARY|PERTUA|PENGERUSI|CHAIRMAN)\b', key)):
                continue
            combined.setdefault(title, []).append(dict(author_id=records[row.author_id], owner_id=row.author_id,
                                                       start_date=day, end_date=day))
    return combined


def perform_author_matching(speech_df, author_df, author_hist_df, context, *,
                            exclude_derived=False, log_unmatched=True, use_constituency=True,
                            authors_preprocessed=False, name_index=None, author_alias_df=None,
                            parliament_history_df=None, parliamentary_cycle_df=None):
    """Match against dated history and optional official PRU evidence.

    A unique official identity can match within its PRU despite derived date
    gaps. Same-name ties require confirmed service evidence, not inferred dates.
    This never creates history records or modifies service/appointment dates.
    """
    if (parliament_history_df is None) != (parliamentary_cycle_df is None):
        raise ValueError('Parliament claims and parliamentary cycles must be provided together')
    if parliament_history_df is not None and not speech_df.empty:
        speech_df = speech_df.copy()
        speech_df['date'] = pd.to_datetime(speech_df['date'])
        groups = speech_df.groupby(['date', 'house'], sort=False, dropna=False)
        if groups.ngroups > 1:
            speech_df['__parliament_order'] = range(len(speech_df))
            results = []; unmatched = []
            for _, group in speech_df.groupby(['date', 'house'], sort=False, dropna=False):
                result, missing = perform_author_matching(
                    group, author_df, author_hist_df, context, exclude_derived=exclude_derived,
                    log_unmatched=log_unmatched, use_constituency=use_constituency,
                    authors_preprocessed=authors_preprocessed, name_index=name_index, author_alias_df=author_alias_df,
                    parliament_history_df=parliament_history_df, parliamentary_cycle_df=parliamentary_cycle_df)
                results.append(result); unmatched.extend(missing)
            return (pd.concat(results).sort_values('__parliament_order').drop(columns='__parliament_order').reset_index(drop=True),
                    list(dict.fromkeys(unmatched)))
    if speech_df.empty or not speech_df['is_annotation'].eq(False).any():
        result = speech_df.copy(); result['author_id'] = None
        return result, []
    # Source review can invalidate an inferred period without deleting an ID.
    # Apply this uniformly to name, constituency and office matching.
    author_hist_df = author_hist_df[
        author_hist_df['exec_posts'] != UNVERIFIED_DERIVED
    ].copy()
    if exclude_derived:
        author_hist_df = author_hist_df[
            author_hist_df['exec_posts'] != 'derived_years_mentioned'
        ].copy()

    # filter out annotation rows
    df_speech_only = speech_df[speech_df["is_annotation"] == False].drop(
        columns=["is_annotation"]
    )

    context.log.info(f"Speech columns: {df_speech_only.columns}")

    columns_to_keep = ["index", "author", "speech", "date", "house"]

    df_speech_only = df_speech_only.loc[:, columns_to_keep]

    # Historical labels use parentheses; modern ones use square brackets.
    # Keep the inner person/constituency available during matching.
    df_speech_only["author_a"] = df_speech_only["author"].str.extract(
        r"^(.*?)(?:\s*[\[(](.*?)[\])])?$"
    )[0]
    df_speech_only["author_b"] = df_speech_only["author"].str.extract(
        r"^(.*?)\s*[\[(](.*?)[\])]$"
    )[1]

    df_speech_only["date"] = pd.to_datetime(df_speech_only["date"])

    # preprocess names for matching
    df_speech_only = preprocess_names_for_matching(
        df_speech_only, "author_a", "author_a_up"
    )
    df_speech_only = preprocess_names_for_matching(
        df_speech_only, "author_b", "author_b_up"
    )
    if not authors_preprocessed:
        author_df = preprocess_names_for_matching(author_df, "name", "name_norm")
    else:
        author_df = author_df.copy()

    # Ensure consistent case for matching
    author_hist_df["area_up"] = author_hist_df["area"].str.upper()
    author_df["name_up"] = author_df["name_norm"].str.upper()
    matching_authors = prepare_author_name_choices(author_df, author_alias_df)
    if author_alias_df is not None and not author_alias_df.empty:
        # Caller caches may contain canonical names only.
        name_index = build_anchored_name_index(matching_authors)
    elif name_index is None:
        name_index = build_anchored_name_index(matching_authors)

    # Ensure the date column is in datetime format
    author_hist_df["start_date"] = pd.to_datetime(author_hist_df["start_date"])
    author_hist_df["end_date"] = pd.to_datetime(author_hist_df["end_date"])

    official = pd.DataFrame()
    parliament_ids = None
    parliament_by_area = None
    confirmed_inactive_ids = set()
    if parliament_history_df is not None:
        first = df_speech_only.iloc[0]
        official, unsupported = parliament_context(parliament_history_df, parliamentary_cycle_df,
                                                   author_hist_df, first['date'], first['house'])
        confirmed_inactive_ids = confirmed_membership_exclusions(official, parliamentary_cycle_df, author_hist_df, first['date'])
        if not official.empty:
            parliament_ids = set(official['author_id'].astype(int))
        if not official.empty:
            parliament_by_area = {}
            for claim in official.loc[~official.author_id.isin(confirmed_inactive_ids)].itertuples(index=False):
                parliament_by_area.setdefault(constituency_key(claim.constituency_name), set()).add(int(claim.author_id))
        if not unsupported.empty:
            context.log.info(f'Parliament claims without a date-covering history row: {unsupported.author_id.nunique()} authors; identity may use PRU evidence, storage must resolve a real history row')

    # Perform matching
    # 1. Get matches by name with temporal validation
    name_matches_a = match_by_name(
        df_speech_only, matching_authors, author_hist_df, "author_a_up", threshold=85,
        log_unmatched=log_unmatched,
        name_index=name_index, preferred_author_ids=parliament_ids, confirmed_inactive_ids=confirmed_inactive_ids,
    )
    name_matches_b = match_by_name(
        df_speech_only, matching_authors, author_hist_df, "author_b_up", threshold=85,
        log_unmatched=log_unmatched,
        name_index=name_index, preferred_author_ids=parliament_ids, confirmed_inactive_ids=confirmed_inactive_ids,
    )

    # 2. Get matches by constituency
    constituency_history = author_hist_df.loc[~author_hist_df.new_author_id.isin(confirmed_inactive_ids)]
    constituency_matches_a = match_by_constituency(
        df_speech_only, constituency_history, "author_a_up", threshold=70,
        log_unmatched=log_unmatched, parliament_by_area=parliament_by_area,
    ) if use_constituency else {}
    constituency_matches_b = match_by_constituency(
        df_speech_only, constituency_history, "author_b_up", threshold=70,
        log_unmatched=log_unmatched, parliament_by_area=parliament_by_area,
    ) if use_constituency else {}

    # 3. Get matches by position/jawatan
    position_to_author = match_position_to_author(author_hist_df)
    if not official.empty:
        position_to_author = _add_parliament_positions(position_to_author, official.loc[~official.author_id.isin(confirmed_inactive_ids)], author_hist_df, df_speech_only.iloc[0]['date'])
    position_matches_a = match_author_by_position(
        df_speech_only, position_to_author, "author_a_up", date_column="date"
    )
    position_matches_b = match_author_by_position(
        df_speech_only, position_to_author, "author_b_up", date_column="date"
    )

    # generate lookups
    author_periods = author_period_lookup(author_hist_df)
    ah_to_author_id = author_hist_df.set_index("record_id")["new_author_id"].to_dict()

    df_result = apply_matches_with_date_context(
        df_speech_only,
        author_hist_df,
        name_matches_a,
        name_matches_b,
        constituency_matches_a,
        constituency_matches_b,
        position_matches_a,
        position_matches_b,
        author_periods,
        ah_to_author_id,
        context,
    )

    # A named person inside an office label must be matched as that person.
    # Existing resolved names retain precedence over potentially incomplete
    # office-history data. A shortened unresolved name may be disambiguated
    # only by a dated unique office whose holder is a name-prefix candidate.
    df_result['author_id'] = df_result['author_id'].astype('object')
    role = re.compile(r'\b(?:MENTERI|MINISTER|SETIAUSAHA|SECRETARY|SPEAKER|PRESIDENT|PENGERUSI|PERTUA|CHAIRMAN)\b')
    for idx, row in df_speech_only.iterrows():
        if pd.notna(row['author_b_up']) and role.search(str(row['author_a_up'])):
            named_owner = name_matches_b.get(row['author_b_up'])
            office_record = position_matches_a.get(row['author_a_up'])
            office_owner = ah_to_author_id.get(office_record)
            if named_owner is None or pd.isna(named_owner):
                # An independently dated unique office may disambiguate a
                # shortened name, but cannot authorize a different name.
                candidates = anchored_name_candidates(row['author_b_up'], matching_authors, name_index)
                explicit = set(matching_authors.loc[
                    matching_authors['name_up'].map(_anchored_name_key)
                    == _anchored_name_key(row['author_b_up']), 'new_author_id'])
                if (pd.notna(row['date']) and office_owner is not None
                        and office_owner in candidates
                        and (not explicit or office_owner in explicit)):
                    df_result.at[idx, 'author_id'] = office_owner
                else:
                    df_result.at[idx, 'author_id'] = 'NO MATCH'
            elif df_result.at[idx, 'author_id'] != named_owner:
                df_result.at[idx, 'author_id'] = 'NO MATCH'
            elif (pd.notna(row['date']) and office_owner is not None
                    and office_owner != named_owner
                    and not _strong_named_identity(
                        row['author_b_up'], named_owner, matching_authors, name_index)):
                # A fuzzy spelling winner must not override an independent
                # dated office holder. Do not substitute the holder either:
                # an unverified spelling variant stays unresolved.
                df_result.at[idx, 'author_id'] = 'NO MATCH'

    # A constituency can support a name, but must not substitute another
    # known person when the explicitly named person's dates do not fit.
    if not official.empty:
        for idx, row in df_result.iterrows():
            selected = row['author_id']
            if selected == 'NO MATCH' or pd.isna(selected):
                continue
            if pd.notna(row['author_a_id']) or pd.notna(row['author_b_id']):
                continue
            known = set()
            named_labels = []
            for column in ('author_a_up', 'author_b_up'):
                name = row[column]
                if pd.isna(name):
                    continue
                owners = anchored_name_candidates(name, matching_authors, name_index) | set(
                    matching_authors.loc[matching_authors.name_up.eq(name), 'new_author_id'])
                if owners:
                    known.update(owners)
                    named_labels.append(name)
            if len(known) > 1 and selected in {row['constituency_a_author_id'], row['constituency_b_author_id']}:
                context.log.info(f'Same-name candidates remain ambiguous: {row["author"]!r}; IDs {sorted(known)}; constituency fallback cannot use derived dates to decide')
                df_result.at[idx, 'author_id'] = 'NO MATCH'
                continue
            selected_keys = {_anchored_name_key(name).replace(' ', '')
                             for name in matching_authors.loc[matching_authors.new_author_id.eq(selected), 'name_up']}
            same_spelling = any(_anchored_name_key(name).replace(' ', '') in selected_keys for name in named_labels)
            compatible_variant = False
            if known and selected not in known and not same_spelling and 'birth_year' in author_df:
                selected_birth = set(author_df.loc[author_df.new_author_id.eq(selected), 'birth_year'].dropna())
                named_birth = set(author_df.loc[author_df.new_author_id.isin(known), 'birth_year'].dropna())
                membership_support = any(selected in parliament_by_area.get(constituency_key(row[column]), set())
                                         for column in ('author_a_up', 'author_b_up') if pd.notna(row[column]))
                if len(selected_birth) == 1 and selected_birth == named_birth and membership_support:
                    # Keep a corroborated spelling variant (e.g. IBRAHIM /
                    # IBHARIM), but not an unrelated name sharing a seat.
                    compatible_variant = any(
                        fuzz.token_sort_ratio(_anchored_name_key(name), _anchored_name_key(candidate)) >= 85
                        for name in named_labels
                        for candidate in matching_authors.loc[matching_authors.new_author_id.eq(selected), 'name_up'])
            if known and selected not in known and not same_spelling and not compatible_variant:
                context.log.info(f'Named speaker conflicts with constituency: {row["author"]!r}; named IDs {sorted(known)}, constituency candidate {selected}; left unmatched')
                df_result.at[idx, 'author_id'] = 'NO MATCH'

    if official.empty:
        # The same rule applies to historical sittings without Parliament
        # coverage: constituency fallback must not undo an unresolved name tie.
        for idx, row in df_result.iterrows():
            selected = row['author_id']
            if selected == 'NO MATCH' or pd.isna(selected) or pd.notna(row['author_a_id']) or pd.notna(row['author_b_id']):
                continue
            if selected not in {row['constituency_a_author_id'], row['constituency_b_author_id']}:
                continue
            owners = set()
            for column in ('author_a_up', 'author_b_up'):
                name = row[column]
                if pd.notna(name):
                    owners.update(anchored_name_candidates(name, matching_authors, name_index))
                    owners.update(matching_authors.loc[matching_authors.name_up.eq(name), 'new_author_id'])
            if len(owners) > 1:
                df_result.at[idx, 'author_id'] = 'NO MATCH'

    # 4. Analyze match rate
    match_rate = (df_result["author_id"] != "NO MATCH").mean() * 100

    # Check if any matched author_ids are invalid (not in author_df)
    # These should be treated as unmatched
    matched_mask = df_result["author_id"] != "NO MATCH"
    if matched_mask.any():
        author_id_to_name = author_df.set_index("new_author_id")["name"].to_dict()
        invalid_matches = df_result[matched_mask].copy()
        invalid_matches["test_name"] = invalid_matches["author_id"].map(author_id_to_name)
        invalid_mask = invalid_matches["test_name"].isna()
        if invalid_mask.any():
            df_result.loc[invalid_matches[invalid_mask].index, "author_id"] = "NO MATCH"
            
    # 5. Review unmatched records
    unmatched = df_result[df_result["author_id"] == "NO MATCH"]
    unmatched_authors = [
        None if pd.isna(author) else author
        for author in unmatched["author"].drop_duplicates()
    ]
    context.log.info(f"Match rate: {match_rate:.2f}% ({len(df_result) - len(unmatched)}/{len(df_result)} records)")

    # Log unmatched authors before setting NO MATCH to None
    if not unmatched.empty:
        unmatched_counts = unmatched["author"].value_counts(dropna=False)
        unique_unmatched = unmatched["author"].unique()
        total_unmatched_mentions = len(unmatched)
        if len(unique_unmatched) > 0:
            unmatched_log_lines = [f"Authors that could not be matched (Total: {len(unique_unmatched)}, {total_unmatched_mentions} mentions):"]
            for author in sorted(unique_unmatched, key=lambda x: str(x)):
                if pd.isna(author):
                    count = unmatched["author"].isna().sum()
                else:
                    count = unmatched_counts[author]
                unmatched_log_lines.append(f"  {author} ({count} mention{'s' if count > 1 else ''})")
            context.log.info("\n".join(unmatched_log_lines))

    df_result.loc[df_result["author_id"] == "NO MATCH", "author_id"] = None

    # Log author matching results
    matched_authors = df_result[df_result["author_id"].notna()].copy()
    if not matched_authors.empty:
        author_id_to_name = author_df.set_index("new_author_id")["name"].to_dict()
        matched_authors["matched_name"] = matched_authors["author_id"].map(author_id_to_name)
        matched_counts = matched_authors["author"].value_counts()
        total_matched_mentions = len(matched_authors)
        unique_matches = matched_authors[["author", "matched_name"]].drop_duplicates()
        unique_matches = unique_matches.sort_values("matched_name", na_position="last")
        
        log_lines = [f"Final author matching results (Total: {len(unique_matches)}, {total_matched_mentions} mentions):"]
        for _, row in unique_matches.iterrows():
            author = row["author"]
            if pd.isna(author):
                count = matched_authors["author"].isna().sum()
            else:
                count = matched_counts[author]
            log_lines.append(f"  {author} → {row['matched_name']} ({count} mention{'s' if count > 1 else ''})")
        
        context.log.info("\n".join(log_lines))

    # Merge with original speech dataframe
    speech_df_final = speech_df.merge(
        df_result[["date", "house", "index", "author_id"]],
        on=["date", "house", "index"],
        how="left",
    )

    return speech_df_final, unmatched_authors
