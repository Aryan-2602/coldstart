// Coldstart resume template: single column, ATS-safe (real text, standard headings, no tables or
// images for content). Data comes from data.json, written by coldstart/resume/render.py.
// To customize, copy this file to resume/template.typ; that copy is used instead.
#let d = json("data.json")

#set document(title: d.header.name + " Resume", author: d.header.name)
#set page(paper: "us-letter", margin: (x: 0.55in, y: 0.5in))
#set text(font: ("Helvetica Neue", "Helvetica", "Arial", "Liberation Sans", "Libertinus Serif"),
          size: 10pt, hyphenate: false, ligatures: false)
#set par(justify: false, leading: 0.48em, spacing: 0.55em)
#set smartquote(enabled: false)
#set list(marker: [•], indent: 0.4em, body-indent: 0.5em, spacing: 0.42em)

#show heading.where(level: 1): it => block(above: 0.85em, below: 0.45em, width: 100%)[
  #text(size: 10.5pt, weight: "bold", it.body)
  #v(-0.65em)
  #line(length: 100%, stroke: 0.5pt)
]

#align(center)[
  #text(size: 16pt, weight: "bold", d.header.name) \
  #d.header.contact.join("  |  ")
  #if d.header.links.len() > 0 [ \ #d.header.links.map(l => link(l.url, l.label)).join("  |  ")]
]

#heading(level: 1, d.headings.education)
#for e in d.education [
  #strong(e.school)#if e.location != "" [, #e.location] #h(1fr) #e.dates \
  #e.degree
  #v(0.15em)
]

#heading(level: 1, d.headings.experience)
#for e in d.experience [
  #strong(e.org) #h(1fr) #e.location \
  #emph(e.title) #h(1fr) #e.dates
  #list(..e.bullets)
  #v(0.2em)
]

#heading(level: 1, d.headings.projects)
#for p in d.projects [
  #strong(p.name)#if p.link != "" [ | #link(p.link, p.link_label)]
  #list(..p.bullets)
]

#heading(level: 1, d.headings.skills)
#for g in d.skills [
  #strong(g.category + ":") #g.names.join(", ") \
]

#if d.achievements.len() > 0 [
  #heading(level: 1, d.headings.achievements)
  #list(..d.achievements)
]
