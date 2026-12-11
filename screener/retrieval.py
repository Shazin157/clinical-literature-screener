import hashlib
import json
import re
import xml.etree.ElementTree as ET
from calendar import month_abbr, month_name, monthrange
from datetime import date, timedelta
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from sklearn.feature_extraction.text import TfidfVectorizer
from .core import (CARDIOVASCULAR_EVENTS, CARDIOVASCULAR_TERMS, RCT_PUBLICATION_TYPE, SGLT2_MEMBERS,
                   Failure, Record, Source, concept_words, is_sglt2_class, is_type2_diabetes, nontrial_publication, request)
from .datasets import active_dataset
from .settings import configured

NCBI = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
EUROPE_PMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
PUBLISHERS = ("pubmed.ncbi.nlm.nih.gov","pmc.ncbi.nlm.nih.gov","bmj.com","springer.com",
              "nature.com","nejm.org","jamanetwork.com","wiley.com","sciencedirect.com",
              "thelancet.com","academic.oup.com","diabetesjournals.org","plos.org","frontiersin.org")


def synthetic(question, scope, trace, path=None):
    with trace.span("retrieval.local"):
        name, dataset = active_dataset(path)
        if dataset is None:
            return Source(name="Local RAG",status="unavailable",
                          note="No local dataset is active. Upload one in Settings to search local records.")
        records = dataset.as_records()
        if records:
            index = TfidfVectorizer(ngram_range=(1,2))
            vectors = index.fit_transform([r.title+" "+r.abstract for r in records])
            query = index.transform([" ".join([question,*scope.model_dump().values()])])
            scores = (vectors @ query.T).toarray().ravel()
            records = [r for score,r in sorted(zip(scores,records),key=lambda x:(-x[0],x[1].id))]
        return Source(name="Local RAG", status="complete" if records else "empty",
                      note=f"{name}: TF-IDF ranking over {len(records)} whole records. All records screened.",records=records)


def search_dates(recent, today=None):
    today = today or date.today()
    if isinstance(recent,tuple):
        return recent
    if not recent:
        return date(2015,1,1), today
    try:
        return today.replace(year=today.year-5), today
    except ValueError:
        return today.replace(year=today.year-5,day=28), today


def requested_publication_window(question, today=None):
    """Resolve explicit publication dates before falling back to the default search window."""
    today = today or date.today()
    token = r"(?:19|20)\d{2}(?:-\d{2}-\d{2})?(?!\d)"

    def boundary(value, *, end=False):
        if len(value)==4:
            return date(int(value),12,31) if end else date(int(value),1,1)
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise Failure(f"Invalid publication date {value}. Use YYYY-MM-DD.") from exc

    between = re.search(rf"\b(?:from\s+|between\s+)?({token})\s*(?:to\b|through\b|and\b|[-–—])\s*({token})",question,re.I)
    lower = re.search(rf"\b(since|from|after|on or after)\s+({token})",question,re.I)
    upper = re.search(rf"\b(on or before|before|through|until|up to)\s+({token})",question,re.I)
    single = re.search(rf"\b(?:published in|publication year|during|in)\s+({token})(?!\s+(?:participants?|adults?|patients?|subjects?|people)\b)",question,re.I)
    relative = re.search(r"\b(?:last|past|previous)\s+(\d{1,2}|five)\s+years?\b",question,re.I)
    if between:
        start,end = boundary(between[1]),boundary(between[2],end=True)
    elif lower or upper:
        start = boundary(lower[2]) if lower else date(1900,1,1)
        end = boundary(upper[2],end=upper[1].casefold()!="before") if upper else today
        if lower and lower[1].casefold()=="after":
            start = boundary(lower[2],end=True)+timedelta(days=1)
        if upper and upper[1].casefold()=="before":
            end -= timedelta(days=1)
    elif single:
        start,end = boundary(single[1]),boundary(single[1],end=True)
    elif relative:
        years = 5 if relative[1].casefold()=="five" else int(relative[1])
        year = today.year-years
        start,end = today.replace(year=year,day=min(today.day,monthrange(year,today.month)[1])),today
    else:
        return None
    end = min(end,today)
    if start>end:
        raise Failure("The requested publication dates do not form a search window up to today.")
    return start,end


def custom_search_terms(scope, format_term):
    terms=[]
    treatment=concept_words(scope.treatment.split("(",1)[0])
    if is_sglt2_class(scope.treatment):
        class_terms=("sglt2","sglt-2","sodium glucose cotransporter 2",*SGLT2_MEMBERS)
        terms.append("("+" OR ".join(map(format_term,class_terms))+")")
        treatment=()
    broad = re.search(CARDIOVASCULAR_EVENTS,scope.outcome,re.I)
    if broad:
        terms.append(alternatives(CARDIOVASCULAR_TERMS, format_term))
    words = dict.fromkeys((*treatment, *(() if broad else concept_words(scope.outcome))))
    spelling={"hospitalisation":"hospitalization","hospitalization":"hospitalisation",
              "hospitalisations":"hospitalizations","hospitalizations":"hospitalisations"}
    for word in words:
        if word=="ct":
            aliases=map(format_term, ("ct","ldct","computed tomography","computed tomographic"))
            terms.append("("+" OR ".join(aliases)+")")
        elif word in spelling:
            terms.append(f"({format_term(word)} OR {format_term(spelling[word])})")
        else:
            terms.append(format_term(word))
    if not terms:
        raise Failure("Enter searchable intervention and outcome terms.")
    return terms


def alternatives(terms, format_term):
    return "(" + " OR ".join(map(format_term, terms)) + ")"


def literature_terms(scope, format_term, plan=None):
    if is_type2_diabetes(scope.population):
        # Some trial abstracts say only diabetes. Eligibility checks the precise population.
        population = [alternatives(("type 2 diabetes", "type II diabetes", "t2dm", "diabetes"),format_term)]
    elif re.search(r"\bsmok(?:ing|ers?)\b",scope.population,re.I):
        population = [alternatives(("smoking","smoker","smokers","tobacco"),format_term)]
    else:
        population = [format_term(word) for word in concept_words(scope.population)
                      if word not in {"adults","adult","people","persons","patients","participants","aged","history"}]
    if plan is None:
        return " AND ".join([*population,*custom_search_terms(scope,format_term)])
    broad_terms = CARDIOVASCULAR_TERMS if re.search(CARDIOVASCULAR_EVENTS,scope.outcome,re.I) else ()
    wording = plan.render_terms(format_term,broad_terms)
    return " AND ".join([*population,wording])


def pubmed_query(scope, recent=False, today=None, *, plan=None):
    start, today = search_dates(recent,today)
    query = literature_terms(scope,lambda term:f'"{term}"[tiab]',plan)
    return query+f' AND "{RCT_PUBLICATION_TYPE}"[pt] AND ("{start:%Y/%m/%d}"[dp] : "{today:%Y/%m/%d}"[dp])'


def xml_text(node):
    return "" if node is None else "".join(node.itertext()).strip()


def publication_date(value):
    """Normalize explicitly reported date components without filling missing ones."""
    match = re.fullmatch(r"(\d{4})(?:[-/ ](\d{1,2}|[A-Za-z]+)(?:[-/ ](\d{1,2}))?)?", value.strip())
    if not match:
        return None
    year, month, day = match.groups()
    if month is None or not 1 <= int(year) <= 9999:
        return year if int(year) else None
    if month.isdigit():
        month_number = int(month)
    else:
        month_number = next((i for i in range(1,13) if month.casefold() in
                             {month_abbr[i].casefold(),month_name[i].casefold()}),0)
    if not 1 <= month_number <= 12:
        return year
    if day:
        try:
            return date(int(year),month_number,int(day)).isoformat()
        except ValueError:
            pass
    return f"{year}-{month_number:02}"


def publication_in_window(record, start, end):
    if len(record.publication_date or "")==10:
        return start<=date.fromisoformat(record.publication_date)<=end
    if len(record.publication_date or "")==7:
        year,month=map(int,record.publication_date.split("-"))
        return start<=date(year,month,1) and date(year,month,monthrange(year,month)[1])<=end
    return bool(record.year and start<=date(record.year,1,1) and date(record.year,12,31)<=end)


def xml_publication_date(node):
    if node is None:
        return None
    year,month,day = (node.findtext(key, "").strip() for key in ("Year","Month","Day"))
    value = node.findtext("MedlineDate") or (f"{year} {month} {day}" if year and month else year)
    return publication_date(value)


def parse_article(item):
    article = item.find("MedlineCitation/Article")
    if article is None:
        return None
    pmid = item.findtext("MedlineCitation/PMID")
    if not pmid or not pmid.isdigit():
        return None
    pub = article.find("Journal/JournalIssue/PubDate")
    issue_date = xml_publication_date(pub)
    online_date = xml_publication_date(article.find("ArticleDate[@DateType='Electronic']"))
    published = max((value for value in (issue_date,online_date) if value),key=len,default=None)
    year = re.search(r"\b(?:19|20)\d{2}\b",xml_text(pub.find("MedlineDate"))) if pub is not None else None
    publication_year = (issue_date or (year[0] if year else None) or online_date)
    return Record(id="PMID"+pmid, origin="Public", via="PubMed",
                  title=xml_text(article.find("ArticleTitle")),year=int(publication_year[:4]) if publication_year else None,
                  publication_date=published,
                  abstract="\n".join(xml_text(x) for x in article.findall("Abstract/AbstractText")),
                  types=", ".join(xml_text(x) for x in article.findall("PublicationTypeList/PublicationType")),
                  doi=item.findtext("PubmedData/ArticleIdList/ArticleId[@IdType='doi']","").lower(),
                  url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/")


def pubmed(scope, recent, cap, trace, plan=None):
    searched_on = date.today()
    start,end = search_dates(recent,searched_on)
    query = pubmed_query(scope,(start,end),plan=plan)
    info = f"Search date {searched_on}. Query {query}. "
    if plan is not None:
        info += "Used reviewed query suggestions. "
    common = {"db":"pubmed","tool":"clinical_literature_screener"}
    for setting, parameter in (("NCBI_EMAIL","email"),("NCBI_API_KEY","api_key")):
        if value := configured(setting):
            common[parameter] = value
    data = request(trace,"pubmed.search","GET",NCBI+"esearch.fcgi",
                   params={**common,"term":query,"sort":"relevance","retmax":cap,"retmode":"json"}).json()["esearchresult"]
    ids, count = data["idlist"][:cap], int(data["count"])
    if not ids:
        return Source(name="PubMed",status="empty",note=info+"Zero matches.",publication_window=(start,end),searched_on=searched_on)
    trace.wait(0.4)
    xml = request(trace,"pubmed.fetch","GET",NCBI+"efetch.fcgi",
                  params={**common,"id":",".join(ids),"retmode":"xml"}).content
    fetched = [r for node in ET.fromstring(xml).findall("PubmedArticle")[:len(ids)] if (r:=parse_article(node))]
    records = [r for r in fetched if RCT_PUBLICATION_TYPE.lower() in {t.strip().lower() for t in r.types.split(",")}
               and (r.year is None or min(2015,start.year)<=r.year<=searched_on.year)]
    filtered = len(fetched)-len(records)
    note = (f"Retrieved {len(fetched)} of {count} indexed trial matches by relevance. Cap {cap}. "
            f"Pre-screened {filtered} for publication type or year and passed {len(records)} to eligibility. "
            "Indexing narrows retrieval. Eligibility still checks the study's actual design.")
    return Source(name="PubMed",status="complete" if len(fetched)==count else "partial",
                  note=info+note,records=records,candidates_checked=len(ids),publication_window=(start,end),searched_on=searched_on)


def record_keys(record):
    doi = record.doi.strip().lower().removeprefix("https://doi.org/").removeprefix("http://dx.doi.org/")
    return {key for key in (record.id, doi, record.url.rstrip("/")) if key}


def novel_records(records, known):
    seen = {key for record in known for key in record_keys(record)}
    for record in records:
        keys = record_keys(record)
        if not seen.intersection(keys):
            seen.update(keys)
            yield record


def europe_pmc(scope, recent, cap, trace, known, plan=None):
    searched_on = date.today()
    start,end = search_dates(recent,searched_on)
    terms = literature_terms(scope,lambda term:f'TITLE_ABS:"{term}"',plan)
    query = " AND ".join([terms,"(SRC:MED OR SRC:PMC)","HAS_ABSTRACT:Y",
                         f"FIRST_PDATE:[{start} TO {end}]"])
    data = request(trace,"europe_pmc.search","GET",EUROPE_PMC,
                   params={"query":query,"resultType":"core","format":"json","pageSize":cap}).json()
    hits = int(data["hitCount"])
    entries = data["resultList"]["result"][:cap]
    found = []
    for item in entries:
        source, original_id = item.get("source",""), item.get("id","")
        if source not in {"MED","PMC"} or not re.fullmatch(r"[A-Za-z0-9]+",original_id) or not item.get("title"):
            continue
        pmid = str(item.get("pmid") or (original_id if source=="MED" else ""))
        year = str(item.get("pubYear") or "")
        journal = item.get("journalInfo") or {}
        # firstPublicationDate may include estimated month/day components.
        published = max((value for key in ("printPublicationDate","electronicPublicationDate")
                         if (value:=publication_date(str(item.get(key) or journal.get(key) or "")))),
                        key=len,default=None)
        found.append(Record(
            id="PMID"+pmid if pmid.isdigit() else f"EPMC-{source}-{original_id}", origin="Public",via="Europe PMC",
            title=BeautifulSoup(item["title"],"html.parser").get_text(" ",strip=True),
            abstract=BeautifulSoup(item.get("abstractText") or "","html.parser").get_text(" ",strip=True),
            year=int(year) if re.fullmatch(r"\d{4}",year) else int(published[:4]) if published else None,
            publication_date=published, doi=item.get("doi") or "",
            types=", ".join((item.get("pubTypeList") or {}).get("pubType",[])),
            url=f"https://europepmc.org/article/{source}/{original_id}",
        ))
    records = list(novel_records(found,known))
    deterministic = sum(bool(r.year and not 2015<=r.year<=end.year or nontrial_publication(r)) for r in records)
    note = (f"Search date {searched_on}. Query {query}. Checked {len(entries)} of {hits} matches. Cap {cap}. "
            f"{len(found)-len(records)} duplicates omitted and {len(records)} new records retrieved. "
            f"{deterministic} definite publication-type or year exclusions require no model call.")
    return Source(name="Europe PMC",status="empty" if not hits else ("partial" if hits>len(found) else "complete"),
                  note=note,records=records,candidates_checked=len(entries),publication_window=(start,end),searched_on=searched_on)


def publisher(url):
    u = urlparse(url)
    return (u.scheme=="https" and not u.username and not u.password and u.port in (443,None)
            and any(u.hostname==h or (u.hostname or "").endswith("."+h) for h in PUBLISHERS))


def article_page(url, trace):
    for _ in range(3):
        if not publisher(url):
            return None
        with request(trace,"web.article","GET",url,timeout=12,allow_redirects=False,stream=True) as response:
            if response.is_redirect:
                url = urljoin(url,response.headers["Location"])
                continue
            if response.status_code!=200:
                return None
            chunks = bytearray()
            for chunk in response.iter_content(16384):
                chunks.extend(chunk)
                if len(chunks)>2_000_000:
                    break
        soup=BeautifulSoup(bytes(chunks),"html.parser")
        def meta(name):
            tag=soup.find("meta",attrs={"name":name})
            return (tag.get("content") or "").strip() if tag else ""
        title=meta("citation_title")
        node=soup.select_one("#abstract, section.abstract, .abstract-content, .article-section__abstract")
        abstract=meta("citation_abstract") or (node.get_text(" ",strip=True) if node else "")
        if not title or len(abstract)<70:
            return None
        doi=meta("citation_doi").lower()
        pmid=meta("citation_pmid")
        reported_date=meta("citation_publication_date") or meta("citation_date")
        published=publication_date(reported_date)
        date_match=re.search(r"(?:19|20)\d\d",reported_date)
        return Record(id="PMID"+pmid if pmid.isdigit() else "WEB-"+hashlib.sha256((doi or url).encode()).hexdigest()[:12],
                      origin="Public",via="Publisher web search",title=title,abstract=abstract[:18000],
                      year=int(date_match[0]) if date_match else None,publication_date=published,url=url,doi=doi)
    return None


def web_search(scope, trace, known, reason, cap):
    query=" ".join(scope.model_dump().values())+" randomized trial"
    key=configured("TAVILY_API_KEY")
    if not key:
        raise Failure("Tavily API key not configured. Add it under Settings → Web search.")
    data=request(trace,"tavily.search","POST","https://api.tavily.com/search",
                 headers={"Authorization":"Bearer "+key},
                 json={"query":query,"search_depth":"basic","max_results":cap,"include_domains":list(PUBLISHERS)},
                 allow_redirects=False).json()
    entries=data.get("results") if isinstance(data,dict) else None
    if not isinstance(entries,list):
        raise Failure("Tavily returned an invalid results list.")
    entries=entries[:cap]
    urls=dict.fromkeys(item["url"] for item in entries
                      if isinstance(item,dict) and isinstance(item.get("url"),str) and publisher(item["url"]))
    found=[]
    gaps=0
    for url in urls:
        try:
            r=article_page(url,trace)
        except Failure:
            r=None
        if not r:
            gaps+=1
        else:
            r.via="Tavily web search"
            found.append(r)
    results=list(novel_records(found,known))
    return Source(name="Tavily",status="partial" if gaps else ("complete" if results else "empty"),
                  note=(f"{reason} • {date.today()} • {query}. Checked {len(entries)} search candidates (cap {cap}) "
                        f"and scanned {len(urls)} publisher pages; {gaps} inaccessible or missing abstracts."),
                  records=results,candidates_checked=len(entries))
