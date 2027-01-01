import sys
hdr=open(sys.argv[1]).readline().rstrip("\n").split("\t")
base={"*organism":"Homo sapiens","taxonomy_id":"9606","*collection_date":"2000-01-01","*geo_loc_name":"Japan","age":"30"}
rows=[
 ("bt01_valid","valid baseline",{}),
 ("bt02_organism_typo","organism typo",{"*organism":"Homo sapien","taxonomy_id":""}),
 ("bt03_organism_taxid_mismatch","organism and taxonomy_id mismatch",{"taxonomy_id":"3702"}),
 ("bt04_genus_only","genus level organism",{"*organism":"Escherichia","taxonomy_id":"561"}),
 ("bt05_future_date","future collection_date",{"*collection_date":"2099-01-01"}),
 ("bt06_bad_date","invalid collection_date",{"*collection_date":"2020/13/45"}),
 ("bt07_bad_country","country not in CV",{"*geo_loc_name":"Japn"}),
 ("bt08_bad_latlon","invalid lat_lon",{"lat_lon":"35.1 139.2"}),
 ("bt09_latlon_country_conflict","lat_lon contradicts geo_loc_name",{"*geo_loc_name":"France","lat_lon":"35.68 N 139.76 E"}),
 ("bt10_bad_bioproject","invalid BioProject accession",{"bioproject_id":"PRJDB"}),
 ("bt12_bad_sex","sex not appropriate",{"sex":"unknownsex"}),
 ("bt13_bad_culture_collection","culture_collection format",{"culture_collection":"NBRC1"}),
 ("bt14_unknown_institution","culture_collection institution not registered",{"culture_collection":"ZZZZQ:12345"}),
 ("bt15_voucher_on_bacteria","specimen_voucher for bacteria",{"*organism":"Escherichia coli","taxonomy_id":"562","specimen_voucher":"UAM:Mamm:52179"}),
 ("bt16_invalid_missing","invalid missing value in age",{"age":"NA"}),
 ("bt17_missing_optional","missing value for optional attribute",{"tissue":"missing"}),
 ("bt18_html","HTML markup",{"description":"<b>bold</b> description"}),
 ("bt19_non_ascii","non ascii character",{"description":"café sample"}),
 ("bt20_value_equals_name","value same as attribute name",{"tissue":"tissue"}),
 ("bt21_mandatory_missing","mandatory attribute empty",{"*collection_date":""}),
 ("bt22_dup_name","duplicated sample name 1",{"sex":"male"}),
 ("bt22_dup_name","duplicated sample name 2",{"sex":"female"}),
 ("bt24_dup_title_a","duplicated title",{"age":"31"}),
 ("bt24_dup_title_b","duplicated title",{"age":"32"}),
 ("bt26_identical_a","identical attributes",{"age":"40","biological_replicate":"1"}),
 ("bt26_identical_b","identical attributes 2",{"age":"40","biological_replicate":"1"}),
 ("bt28_"+"x"*100,"too long sample name",{"age":"28"}),
 ("bt29_geo_format","geo_loc_name format",{"*geo_loc_name":"Japan Tokyo"}),
]
out=["\t".join(hdr)]
for name,title,ov in rows:
    v=dict(base); v["*sample_name"]=name; v["*sample_title"]=title; v["biological_replicate"]=str(len(out)); v.update(ov)
    out.append("\t".join(v.get(h,"") for h in hdr))
open(sys.argv[2],"w").write("\n".join(out)+"\n")
