# Exact Docker source checkouts

`medre-lab sources fetch` provisions detached clones for the entries in
`sources.lock.json`. `medre-lab docker prepare` verifies the selected commits and
can reconcile clean checkouts to the lock. Keep the lab checkouts while
containers mount them.

The MMRelay image installs the Matrix adapter through `git+file`, so its Matrix
checkout needs an independent Git object store that the image build can copy.
Preparation completes a previously partial Matrix clone at the selected commit.
Other sources supply package or archive contents and can use partial clones.

Candidate qualification can select different exact commits by editing the lock.
The generated environment points both the core bake and mounted core at the
same selection. Missing or dirty tracked sources fail before build. Generated
checkouts and local environment are ignored by Git.
