--
-- PostgreSQL database dump
--

-- A made-up pottery club in the layout of BIRD Mini-Dev's PostgreSQL dump: every table in the
-- public schema, simple names lowercased, names with spaces quoted, data in COPY blocks.
-- Every person, email and phone number here is invented.

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: event; Type: TABLE; Schema: public; Owner: bird
--

CREATE TABLE public.event (
    event_id bigint NOT NULL,
    event_name text,
    "Event Date" text,
    host text,
    seats text,
    cone double precision,
    flyer bytea
);


ALTER TABLE public.event OWNER TO bird;

--
-- Name: event_event_id_seq; Type: SEQUENCE; Schema: public; Owner: bird
--

CREATE SEQUENCE public.event_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


ALTER TABLE public.event_event_id_seq OWNER TO bird;

--
-- Name: event_event_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: bird
--

ALTER SEQUENCE public.event_event_id_seq OWNED BY public.event.event_id;


--
-- Name: member; Type: TABLE; Schema: public; Owner: bird
--

CREATE TABLE public.member (
    member_id text NOT NULL,
    first_name text,
    last_name text,
    email text,
    phone text,
    "Join Date" date,
    "Dues Paid" double precision,
    studio_key bigint,
    locker bigint,
    "position" text
);


ALTER TABLE public.member OWNER TO bird;

--
-- Name: event event_id; Type: DEFAULT; Schema: public; Owner: bird
--

ALTER TABLE ONLY public.event ALTER COLUMN event_id SET DEFAULT nextval('public.event_event_id_seq'::regclass);


--
-- Data for Name: event; Type: TABLE DATA; Schema: public; Owner: bird
--

COPY public.event (event_id, event_name, "Event Date", host, seats, cone, flyer) FROM stdin;
1	Wheel basics	2023-02-04 10:00:00	mem01	12	6	\\x89504e47
2	Raku night	2023-05-17 18:30:00	mem03	8	5.5	\N
3	Open studio	2023-09-09 13:00:00	mem03	open	6	\N
4	Glaze chemistry	2024-03-12 19:00:00	mem01	10	10	\\xffd8ffe0
5	Holiday sale	2024-12-07 09:00:00	mem05	open	6.5	\N
6	Slab building	2025-02-22 11:00:00	mem08	14	6	\N
\.


--
-- Data for Name: member; Type: TABLE DATA; Schema: public; Owner: bird
--

COPY public.member (member_id, first_name, last_name, email, phone, "Join Date", "Dues Paid", studio_key, locker, "position") FROM stdin;
mem01	Odalys	Brennick	odalys.brennick@example.com	(201) 555-0142	2022-09-14	45.5	3	\N	Glaze lead
mem02	Tamsin	Okoro	tamsin.okoro@example.org	(201) 555-0187	2023-01-08	60	4	\N	Member
mem03	Wren	Halvorsen	wren.h@example.net	(347) 555-0119	2023-03-22	45.5	7	\N	Kiln steward
mem04	Idris	Castellane	idris.castellane@example.com	(347) 555-0163	2023-06-30	30.25	12	\N	Member
mem05	Marisol	Feaney	marisol.feaney@example.org	(718) 555-0101	2024-02-11	60	15	\N	Treasurer
mem06	Bram	Udeh	bram.udeh@example.net	(718) 555-0175	2024-05-19	0	21	\N	Member
mem07	Juno	Ashgrove	juno.ashgrove@example.com	(917) 555-0128	2024-08-02	45.5	1099511627776	\N	Member
mem08	Petra	Lindqvist	petra.lindqvist@example.org	(917) 555-0196	2025-01-15	30.25	1099511627790	\N	Secretary
\.


--
-- Name: event_event_id_seq; Type: SEQUENCE SET; Schema: public; Owner: bird
--

SELECT pg_catalog.setval('public.event_event_id_seq', 6, true);


--
-- Name: event event_pkey; Type: CONSTRAINT; Schema: public; Owner: bird
--

ALTER TABLE ONLY public.event
    ADD CONSTRAINT event_pkey PRIMARY KEY (event_id);


--
-- Name: member member_pkey; Type: CONSTRAINT; Schema: public; Owner: bird
--

ALTER TABLE ONLY public.member
    ADD CONSTRAINT member_pkey PRIMARY KEY (member_id);


--
-- Name: idx_pottery_member_email; Type: INDEX; Schema: public; Owner: bird
--

CREATE UNIQUE INDEX idx_pottery_member_email ON public.member USING btree (email);


--
-- Name: event event_host_fkey; Type: FK CONSTRAINT; Schema: public; Owner: bird
--

ALTER TABLE ONLY public.event
    ADD CONSTRAINT event_host_fkey FOREIGN KEY (host) REFERENCES public.member(member_id);


--
-- PostgreSQL database dump complete
--

